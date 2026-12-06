import sqlite3
import asyncio
import time
import os
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes, MessageHandler, filters

TOKEN = os.environ.get("TOKEN", "ISI_TOKEN_DISINI")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
CHANNEL_TESTIMONI = os.environ.get("CHANNEL_TESTIMONI", "RanggaShoping")
ADMIN_USERNAME = "Galtzyyo"
SEABANK_REKENING = "901727395930"
SEABANK_NAMA = "CIT***"
BOT_USERNAME = os.environ.get("BOT_USERNAME", "wabadakstore_bot")

# Batas waktu state "menunggu bukti transfer" (detik). Lewat ini, state hangus
# supaya foto acak yang dikirim user belakangan tidak dianggap bukti lama.
BATAS_TUNGGU_BUKTI = 24 * 3600
# Order pending yang sama (user + paket) dipakai ulang dalam rentang ini,
# supaya tombol "setuju" yang tertekan dua kali tidak membuat order dobel.
BATAS_ORDER_PENDING = 3600


def rp(n):
    """Format angka jadi Rupiah: 150000 -> 'Rp 150.000'."""
    return "Rp " + f"{int(n):,}".replace(",", ".")


def sensor_teks(teks):
    """Sensor teks: tampilkan 2 karakter pertama + bintang + 1 karakter terakhir."""
    if not teks or len(teks) <= 2:
        return "***"
    if len(teks) <= 4:
        return teks[0] + "*" * (len(teks) - 1)
    return teks[:2] + "*" * (len(teks) - 3) + teks[-1]


PAKET = {
    "1": {"nama": "WA Badak Garansi 7 Hari", "deskripsi": "Max Spam 500 Nomor/Hari", "harga": 150000, "garansi": "7 Hari"},
    "2": {"nama": "WA Badak Verif Garansi 3 Bulan", "deskripsi": "Max Spam 1000 Nomor/Hari", "harga": 300000, "garansi": "3 Bulan"},
    "3": {"nama": "WA Badak Api Verif FBM Garansi 5 Bulan", "deskripsi": "Max Spam 1500 Nomor/Hari", "harga": 500000, "garansi": "5 Bulan"},
    "4": {"nama": "Meta One", "deskripsi": "WhatsApp Meta One Premium", "harga": 200000, "garansi": "Seumur Hidup"},
}


def keyboard_paket():
    """Keyboard daftar paket, dibuat dari data PAKET agar selalu konsisten."""
    tombol = []
    for nomor, p in PAKET.items():
        if nomor == "4":
            label = p["nama"] + " - " + rp(p["harga"])
        else:
            label = "Beli Paket " + nomor + " - " + rp(p["harga"])
        tombol.append([InlineKeyboardButton(label, callback_data="beli|" + nomor)])
    tombol.append([
        InlineKeyboardButton("📦 Order Saya", callback_data="order_saya"),
        InlineKeyboardButton("🛒 Cara Order", callback_data="cara_order"),
        InlineKeyboardButton("❓ FAQ", callback_data="faq"),
    ])
    tombol.append([
        InlineKeyboardButton("Testimoni", url="https://t.me/" + CHANNEL_TESTIMONI),
        InlineKeyboardButton("Admin", url="https://t.me/" + ADMIN_USERNAME),
    ])
    return InlineKeyboardMarkup(tombol)


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def _kolom_ada(c, tabel, kolom):
    c.execute("PRAGMA table_info(" + tabel + ")")
    return any(r[1] == kolom for r in c.fetchall())


def init_db():
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT, joined TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    c.execute('''CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, full_name TEXT, paket TEXT, harga INTEGER, status TEXT DEFAULT "pending", waktu TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    c.execute('''CREATE TABLE IF NOT EXISTS otp_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, full_name TEXT, nomor_wa TEXT, status TEXT DEFAULT "pending", waktu TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    c.execute('''CREATE TABLE IF NOT EXISTS waiting_state (user_id INTEGER PRIMARY KEY, order_id INTEGER, nomor_paket TEXT)''')
    # Migrasi aman untuk database lama: tambah kolom baru hanya bila belum ada.
    if not _kolom_ada(c, "waiting_state", "waktu_ts"):
        c.execute("ALTER TABLE waiting_state ADD COLUMN waktu_ts INTEGER DEFAULT 0")
    if not _kolom_ada(c, "waiting_state", "diingatkan"):
        c.execute("ALTER TABLE waiting_state ADD COLUMN diingatkan INTEGER DEFAULT 0")
    if not _kolom_ada(c, "orders", "bukti_file_id"):
        c.execute("ALTER TABLE orders ADD COLUMN bukti_file_id TEXT")
    conn.commit()
    conn.close()


def set_waiting_bukti(user_id, order_id, nomor_paket):
    conn = sqlite3.connect("toko.db")
    conn.execute(
        "INSERT OR REPLACE INTO waiting_state (user_id, order_id, nomor_paket, waktu_ts, diingatkan) VALUES (?,?,?,?,0)",
        (user_id, order_id, nomor_paket, int(time.time())),
    )
    conn.commit()
    conn.close()


def get_waiting_bukti(user_id):
    """Ambil state menunggu bukti. State yang sudah lewat BATAS_TUNGGU_BUKTI dihapus & dianggap tidak ada."""
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("SELECT order_id, nomor_paket, waktu_ts FROM waiting_state WHERE user_id=?", (user_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        return None
    order_id, nomor_paket, waktu_ts = row
    if not waktu_ts or (time.time() - waktu_ts) > BATAS_TUNGGU_BUKTI:
        clear_waiting_bukti(user_id)
        return None
    return (order_id, nomor_paket)


def clear_waiting_bukti(user_id):
    conn = sqlite3.connect("toko.db")
    conn.execute("DELETE FROM waiting_state WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()


def register_user(user_id, username, full_name):
    """Daftarkan user. Return True kalau user BARU (pertama kali), False kalau sudah pernah terdaftar."""
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id, username, full_name) VALUES (?,?,?)", (user_id, username, full_name))
    baru = c.rowcount > 0
    conn.commit()
    conn.close()
    return baru


def get_order_terakhir_user(user_id, batas=5):
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("SELECT id, paket, harga, status, waktu FROM orders WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, batas))
    result = c.fetchall()
    conn.close()
    return result


def get_semua_user_id():
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("SELECT user_id FROM users")
    result = [r[0] for r in c.fetchall()]
    conn.close()
    return result


def get_antrian_ingatkan():
    """User yang sudah >1 jam menunggu kirim bukti, belum diingatkan, dan state-nya belum hangus."""
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    sekarang = int(time.time())
    c.execute(
        "SELECT user_id, order_id FROM waiting_state WHERE diingatkan=0 AND waktu_ts>0 AND waktu_ts<=? AND waktu_ts>=?",
        (sekarang - 3600, sekarang - BATAS_TUNGGU_BUKTI),
    )
    result = c.fetchall()
    conn.close()
    return result


def tandai_diingatkan(user_id):
    conn = sqlite3.connect("toko.db")
    conn.execute("UPDATE waiting_state SET diingatkan=1 WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()


def simpan_order(user_id, username, full_name, paket, harga):
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("INSERT INTO orders (user_id, username, full_name, paket, harga) VALUES (?,?,?,?,?)", (user_id, username, full_name, paket, harga))
    order_id = c.lastrowid
    conn.commit()
    conn.close()
    return order_id


def cari_order_pending(user_id, paket_nama):
    """Cari order pending milik user untuk paket yang sama yang masih segar (anti order dobel)."""
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute(
        "SELECT id FROM orders WHERE user_id=? AND paket=? AND status='pending' AND waktu >= datetime('now', ?) ORDER BY id DESC LIMIT 1",
        (user_id, paket_nama, "-" + str(BATAS_ORDER_PENDING) + " seconds"),
    )
    row = c.fetchone()
    conn.close()
    return row[0] if row else None


def ambil_order(order_id):
    """Ambil satu order lengkap: (user_id, full_name, username, paket, harga, status, bukti_file_id) atau None."""
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("SELECT user_id, full_name, username, paket, harga, status, bukti_file_id FROM orders WHERE id=?", (order_id,))
    row = c.fetchone()
    conn.close()
    return row


def selesaikan_order(order_id):
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("UPDATE orders SET status='selesai' WHERE id=?", (order_id,))
    conn.commit()
    conn.close()


def simpan_bukti_file_id(order_id, file_id):
    """Simpan file_id foto bukti ke database (aman dari restart bot, tidak lagi di memori)."""
    conn = sqlite3.connect("toko.db")
    conn.execute("UPDATE orders SET bukti_file_id=? WHERE id=?", (file_id, order_id))
    conn.commit()
    conn.close()


def cek_punya_order_selesai(user_id):
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM orders WHERE user_id=? AND status='selesai'", (user_id,))
    result = c.fetchone()[0]
    conn.close()
    return result > 0


def simpan_otp(user_id, username, full_name, nomor_wa):
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("INSERT INTO otp_requests (user_id, username, full_name, nomor_wa) VALUES (?,?,?,?)", (user_id, username, full_name, nomor_wa))
    otp_id = c.lastrowid
    conn.commit()
    conn.close()
    return otp_id


def cek_otp_pending(user_id):
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM otp_requests WHERE user_id=? AND status='pending'", (user_id,))
    result = c.fetchone()[0]
    conn.close()
    return result > 0


def ambil_status_otp(otp_id):
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("SELECT status FROM otp_requests WHERE id=?", (otp_id,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else None


def selesaikan_otp(otp_id):
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("UPDATE otp_requests SET status='selesai' WHERE id=?", (otp_id,))
    conn.commit()
    conn.close()


def get_statistik():
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM users")
    total_user = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM orders")
    total_order = c.fetchone()[0]
    c.execute("SELECT COUNT(*), COALESCE(SUM(harga),0) FROM orders WHERE status='selesai'")
    r = c.fetchone()
    order_selesai, pemasukan = r[0], r[1]
    c.execute("SELECT COUNT(*) FROM orders WHERE status='pending'")
    order_pending = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM otp_requests")
    total_otp = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM otp_requests WHERE status='pending'")
    otp_pending = c.fetchone()[0]
    conn.close()
    return total_user, total_order, order_selesai, order_pending, pemasukan, total_otp, otp_pending


def get_semua_order():
    conn = sqlite3.connect("toko.db")
    c = conn.cursor()
    c.execute("SELECT id, full_name, username, paket, harga, status, waktu FROM orders ORDER BY waktu DESC LIMIT 20")
    result = c.fetchall()
    conn.close()
    return result


def nomor_wa_valid(nomor):
    """Validasi format nomor WA sederhana: hanya angka, awalan 62, panjang 10-15."""
    return nomor.isdigit() and nomor.startswith("62") and 10 <= len(nomor) <= 15


# ---------------------------------------------------------------------------
# Handler perintah
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    user_baru = register_user(user.id, user.username or "", user.first_name)
    if user_baru:
        # Kabari admin ada user baru, biar bot terasa hidup. Gagal kirim tidak masalah.
        try:
            total = get_statistik()[0]
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text="👋 USER BARU!\n\nNama: " + user.first_name + "\nUsername: @" + str(user.username) + "\nUser ID: " + str(user.id) + "\n\nTotal user sekarang: " + str(total)
            )
        except Exception as e:
            print("Gagal kirim notif user baru ke admin:", e)
    daftar = ""
    for nomor, p in PAKET.items():
        daftar += "Paket " + nomor + " - " + p["nama"] + "\n" + p["deskripsi"] + "\n" + rp(p["harga"]) + "\n\n"
    perintah = "".join("/beli" + n + " - Beli Paket " + n + "\n" for n in PAKET)
    teks = (
        "Selamat Datang di WA Badak Store!\n\n"
        "Halo " + user.first_name + "!\n"
        "Kami menyediakan Nomor WA Badak berkualitas tinggi.\n\n"
        "DAFTAR PRODUK:\n\n"
        + daftar +
        "Cara Order:\n"
        + perintah +
        "/minta_otp - Request kode OTP (khusus pembeli)\n\n"
        "Testimoni: t.me/" + CHANNEL_TESTIMONI + "\n"
        "Admin: t.me/" + ADMIN_USERNAME
    )
    keyboard = keyboard_paket()
    try:
        with open("poster.png", "rb") as foto:
            await update.message.reply_photo(
                photo=foto,
                caption=teks,
                reply_markup=keyboard
            )
    except Exception:
        await update.message.reply_text(teks, reply_markup=keyboard)


def buat_handler_beli(nomor):
    """Buat handler /beli<n> untuk satu paket (menggantikan 4 fungsi yang nyaris sama)."""
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        p = PAKET[nomor]
        teks = "Kamu memilih:\n" + p["nama"] + "\n" + p["deskripsi"] + "\nGaransi: " + p["garansi"] + "\nHarga: " + rp(p["harga"]) + "\n\nApakah kamu setuju membeli paket ini?"
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Ya, Saya Setuju", callback_data="setuju|" + nomor)], [InlineKeyboardButton("Batal", callback_data="batal")]])
        await update.message.reply_text(teks, reply_markup=keyboard)
    return handler


async def minta_otp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not cek_punya_order_selesai(user.id):
        await update.message.reply_text(
            "Maaf, fitur Request OTP hanya tersedia untuk pembeli yang sudah memiliki order yang dikonfirmasi.\n\n"
            "Silakan beli paket terlebih dahulu!\n"
            "Hubungi admin jika ada pertanyaan: t.me/" + ADMIN_USERNAME
        )
        return
    if cek_otp_pending(user.id):
        await update.message.reply_text("Kamu masih punya request OTP yang menunggu diproses admin. Mohon tunggu dulu ya!")
        return
    context.user_data["waiting_otp_nomor"] = True
    await update.message.reply_text("Request Kode OTP\n\nKirim nomor WhatsApp kamu yang ingin diambil OTP-nya.\nFormat: 628xxxxxxxxxx")


async def statistik(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Fitur ini hanya untuk admin.")
        return
    total_user, total_order, order_selesai, order_pending, pemasukan, total_otp, otp_pending = get_statistik()
    teks = "STATISTIK BOT\n\nTotal User: " + str(total_user) + "\n\nORDER:\nTotal: " + str(total_order) + "\nSelesai: " + str(order_selesai) + "\nPending: " + str(order_pending) + "\n\nPemasukan: " + rp(pemasukan) + "\n\nOTP REQUEST:\nTotal: " + str(total_otp) + "\nPending: " + str(otp_pending)
    await update.message.reply_text(teks)


async def riwayat_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Fitur ini hanya untuk admin.")
        return
    orders = get_semua_order()
    if not orders:
        await update.message.reply_text("Belum ada order.")
        return
    teks = "RIWAYAT ORDER (20 Terakhir)\n\n"
    for o in orders:
        emoji = "✅" if o[5] == "selesai" else "⏳"
        teks += emoji + " #" + str(o[0]) + " - " + o[3] + "\nNama: " + o[1] + " (@" + str(o[2]) + ")\nHarga: " + rp(o[4]) + " | " + o[5] + "\n" + str(o[6]) + "\n\n"
    await update.message.reply_text(teks)


async def kirim_ke_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Fitur ini hanya untuk admin.")
        return
    if len(context.args) < 2:
        await update.message.reply_text("Format: /kirim <user_id> <pesan>\n\nContoh:\n/kirim 123456789 Ini nomor WA kamu: 628xxx")
        return
    try:
        uid = int(context.args[0])
        pesan = " ".join(context.args[1:])
        await context.bot.send_message(chat_id=uid, text="Pesan dari Admin:\n\n" + pesan)
        await update.message.reply_text("Pesan berhasil dikirim ke user ID: " + str(uid))
    except Exception as e:
        await update.message.reply_text("Gagal kirim pesan: " + str(e))


# ---------------------------------------------------------------------------
# Handler pesan masuk (foto bukti & teks)
# ---------------------------------------------------------------------------

async def broadcast_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Fitur ini hanya untuk admin.")
        return
    if not context.args:
        await update.message.reply_text("Format: /broadcast <pesan>\n\nContoh:\n/broadcast Promo hari ini! Paket 2 diskon, chat admin ya.")
        return
    pesan = " ".join(context.args)
    user_ids = get_semua_user_id()
    await update.message.reply_text("Mengirim broadcast ke " + str(len(user_ids)) + " user...")
    berhasil, gagal = 0, 0
    for uid in user_ids:
        try:
            await context.bot.send_message(chat_id=uid, text="📣 INFO WA BADAK STORE\n\n" + pesan)
            berhasil += 1
        except Exception:
            gagal += 1
        await asyncio.sleep(0.05)
    await update.message.reply_text("Broadcast selesai!\nBerhasil: " + str(berhasil) + "\nGagal (user blokir bot / tidak aktif): " + str(gagal))


async def detail_order_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Fitur ini hanya untuk admin.")
        return
    if not context.args:
        await update.message.reply_text("Format: /order <id>\n\nContoh:\n/order 12")
        return
    try:
        order_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("ID order harus angka.")
        return
    order = ambil_order(order_id)
    if not order:
        await update.message.reply_text("Order #" + str(order_id) + " tidak ditemukan.")
        return
    uid, nama, username, paket, harga, status = order[0], order[1], order[2], order[3], order[4], order[5]
    emoji = "✅" if status == "selesai" else "⏳"
    teks = (
        "DETAIL ORDER #" + str(order_id) + "\n\n"
        "Buyer: " + nama + " (@" + str(username) + ")\n"
        "User ID: " + str(uid) + "\n"
        "Paket: " + paket + "\n"
        "Harga: " + rp(harga) + "\n"
        "Status: " + emoji + " " + status + "\n\n"
        "Kirim pesan ke buyer:\n/kirim " + str(uid) + " [pesan]"
    )
    await update.message.reply_text(teks)


async def foto_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    row = get_waiting_bukti(user.id)
    if not row:
        return
    order_id, nomor = row[0], row[1]
    # Cek kepemilikan: order harus benar-benar milik pengirim foto ini.
    order = ambil_order(order_id)
    if not order or order[0] != user.id:
        clear_waiting_bukti(user.id)
        await update.message.reply_text("Order tidak ditemukan atau bukan milik kamu. Hubungi admin.")
        return
    p = PAKET.get(nomor)
    if not p:
        clear_waiting_bukti(user.id)
        await update.message.reply_text("Terjadi error, paket tidak ditemukan. Hubungi admin.")
        return
    clear_waiting_bukti(user.id)
    photo = update.message.photo[-1].file_id
    # Simpan file_id foto ke database (tidak lagi di memori bot).
    simpan_bukti_file_id(order_id, photo)
    nama_sensor = sensor_teks(user.first_name)
    username_sensor = sensor_teks(user.username) if user.username else "***"
    caption = (
        "BUKTI TRANSFER MASUK!\n\n"
        "Order ID: #" + str(order_id) + "\n"
        "Nama: " + nama_sensor + "\n"
        "Username: @" + username_sensor + "\n"
        "User ID: " + str(user.id) + "\n\n"
        "Paket: " + p["nama"] + "\n"
        "Harga: " + rp(p["harga"]) + "\n\n"
        "Kirim nomor ke buyer:\n"
        "/kirim " + str(user.id) + " [nomor WA disini]"
    )
    try:
        await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=photo,
            caption=caption,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Konfirmasi Order #" + str(order_id), callback_data="selesai|" + str(order_id) + "|" + str(user.id))
            ]])
        )
    except Exception as e:
        print("Gagal kirim bukti ke admin:", e)
        await update.message.reply_text("Bukti kamu gagal diteruskan ke admin. Coba lagi sebentar lagi atau hubungi admin: t.me/" + ADMIN_USERNAME)
        return
    await update.message.reply_text(
        "Bukti pembayaran diterima!\n"
        "Order ID: #" + str(order_id) + "\n\n"
        "Admin akan segera memproses pesanan kamu."
    )


async def pesan_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if context.user_data.get("waiting_otp_nomor"):
        nomor_wa = update.message.text.strip()
        if not nomor_wa_valid(nomor_wa):
            await update.message.reply_text("Format nomor tidak valid. Gunakan format 628xxxxxxxxxx (hanya angka, 10-15 digit). Coba kirim lagi ya!")
            return
        if cek_otp_pending(user.id):
            context.user_data["waiting_otp_nomor"] = False
            await update.message.reply_text("Kamu masih punya request OTP yang menunggu diproses admin. Mohon tunggu dulu ya!")
            return
        context.user_data["waiting_otp_nomor"] = False
        otp_id = simpan_otp(user.id, user.username or "", user.first_name, nomor_wa)
        try:
            await context.bot.send_message(chat_id=ADMIN_ID, text="REQUEST OTP BARU!\n\nNama: " + user.first_name + "\nUsername: @" + str(user.username) + "\nUser ID: " + str(user.id) + "\nNomor WA: " + nomor_wa + "\nOTP ID: #" + str(otp_id) + "\n\nKirim OTP ke user:\n/kirim " + str(user.id) + " [kode OTP disini]", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("OTP Sudah Dikirim #" + str(otp_id), callback_data="otp_selesai|" + str(otp_id) + "|" + str(user.id))]]))
        except Exception as e:
            print("Gagal kirim request OTP ke admin:", e)
        await update.message.reply_text("Request OTP Terkirim!\nNomor: " + nomor_wa + "\nOTP ID: #" + str(otp_id) + "\n\nAdmin akan mengirimkan kode OTP segera. Harap tunggu!")
    elif get_waiting_bukti(user.id):
        await update.message.reply_text("Kirim FOTO bukti pembayaran kamu, bukan teks.")


async def safe_edit(query, teks, keyboard=None):
    """Edit pesan teks. Kalau pesan sebelumnya foto, hapus dulu lalu kirim baru."""
    try:
        if keyboard:
            await query.edit_message_text(teks, reply_markup=keyboard)
        else:
            await query.edit_message_text(teks)
    except Exception:
        try:
            await query.delete_message()
        except Exception:
            pass
        if keyboard:
            await query.message.chat.send_message(teks, reply_markup=keyboard)
        else:
            await query.message.chat.send_message(teks)


# ---------------------------------------------------------------------------
# Handler tombol (callback)
# ---------------------------------------------------------------------------

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user = update.effective_user
    parts = data.split("|")
    aksi = parts[0]

    if aksi == "batal" and len(parts) == 1:
        context.user_data.pop("waiting_otp_nomor", None)
        clear_waiting_bukti(user.id)
        await safe_edit(query, "Pembelian dibatalkan. Ketik /start untuk kembali.")

    elif aksi == "menu" and len(parts) == 1:
        await safe_edit(query, "WA Badak Store\n\nPilih paket:", keyboard_paket())

    elif aksi == "order_saya" and len(parts) == 1:
        orders = get_order_terakhir_user(user.id)
        if not orders:
            teks = "📦 ORDER SAYA\n\nKamu belum punya order. Yuk order dulu, pilih paketnya di menu!"
        else:
            teks = "📦 ORDER SAYA (terakhir)\n\n"
            for o in orders:
                emoji = "✅" if o[3] == "selesai" else "⏳"
                teks += emoji + " #" + str(o[0]) + " - " + o[1] + "\n" + rp(o[2]) + " | " + o[3] + "\n" + str(o[4]) + "\n\n"
            teks += "Order pending menunggu pembayaran & kirim bukti ya."
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Kembali ke Menu", callback_data="menu")]])
        await safe_edit(query, teks, keyboard)

    elif aksi == "cara_order" and len(parts) == 1:
        teks = (
            "🛒 CARA ORDER\n\n"
            "1. Pilih paket di menu, lalu klik \"Ya, Saya Setuju\"\n"
            "2. Transfer ke rekening SeaBank yang ditampilkan, sesuai nominal persis\n"
            "3. Screenshot bukti transfer kamu\n"
            "4. Klik \"Saya Sudah Transfer - Kirim Bukti\", lalu kirim FOTO buktinya\n"
            "5. Admin memverifikasi, lalu nomor WA Badak dikirim ke chat ini\n\n"
            "Proses verifikasi biasanya cepat di jam aktif. Kalau ada kendala, hubungi admin: t.me/" + ADMIN_USERNAME
        )
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Kembali ke Menu", callback_data="menu")]])
        await safe_edit(query, teks, keyboard)

    elif aksi == "faq" and len(parts) == 1:
        teks = (
            "❓ FAQ\n\n"
            "💳 Pembayaran lewat apa?\nTransfer SeaBank. Detail rekening muncul setelah kamu memilih paket.\n\n"
            "⏱️ Berapa lama prosesnya?\nSetelah bukti transfer kamu kirim, admin memverifikasi lalu mengirim nomornya ke chat ini.\n\n"
            "🛡️ Garansinya bagaimana?\nSetiap paket punya masa garansi (7 hari / 3 bulan / 5 bulan / seumur hidup). Klaim garansi cukup chat admin.\n\n"
            "🔑 Fitur Request OTP buat apa?\nKhusus pembeli yang ordernya sudah dikonfirmasi, untuk mengambil kode OTP nomornya lewat bot ini.\n\n"
            "Masih bingung? Hubungi admin: t.me/" + ADMIN_USERNAME
        )
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Kembali ke Menu", callback_data="menu")]])
        await safe_edit(query, teks, keyboard)

    elif aksi == "beli" and len(parts) == 2 and parts[1] in PAKET:
        nomor = parts[1]
        p = PAKET[nomor]
        teks = "Kamu memilih:\n" + p["nama"] + "\n" + p["deskripsi"] + "\nGaransi: " + p["garansi"] + "\nHarga: " + rp(p["harga"]) + "\n\nApakah kamu setuju membeli paket ini?"
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Ya, Saya Setuju", callback_data="setuju|" + nomor)], [InlineKeyboardButton("Batal", callback_data="batal")]])
        await safe_edit(query, teks, keyboard)

    elif aksi == "setuju" and len(parts) == 2 and parts[1] in PAKET:
        nomor = parts[1]
        p = PAKET[nomor]
        # Anti order dobel: pakai ulang order pending yang sama bila masih segar.
        order_id = cari_order_pending(user.id, p["nama"])
        if order_id is None:
            order_id = simpan_order(user.id, user.username or "", user.first_name, p["nama"], p["harga"])
        teks = (
            "DETAIL PEMBAYARAN\n\n"
            "Paket: " + p["nama"] + "\n"
            "Nominal: " + rp(p["harga"]) + "\n"
            "Order ID: #" + str(order_id) + "\n\n"
            "Transfer ke:\n"
            "Bank: SeaBank\n"
            "No Rekening: " + SEABANK_REKENING + "\n"
            "Atas Nama: " + SEABANK_NAMA + "\n"
            "Nominal: " + rp(p["harga"]) + "\n\n"
            "Cara bayar:\n"
            "1. Transfer sesuai nominal di atas\n"
            "2. Screenshot bukti transfer\n"
            "3. Klik tombol di bawah & kirim foto bukti"
        )
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Saya Sudah Transfer - Kirim Bukti", callback_data="minta_bukti|" + str(order_id) + "|" + nomor)],
            [InlineKeyboardButton("Batal", callback_data="batal")]
        ])
        await safe_edit(query, teks, keyboard)

    elif aksi == "minta_bukti" and len(parts) == 3 and parts[2] in PAKET:
        try:
            order_id = int(parts[1])
        except ValueError:
            await query.answer("Order tidak valid.", show_alert=True)
            return
        nomor = parts[2]
        # KEAMANAN: order harus ada, milik user ini, dan masih pending.
        order = ambil_order(order_id)
        if not order or order[0] != user.id or order[5] != "pending":
            await query.answer("Order tidak ditemukan, bukan milik kamu, atau sudah diproses.", show_alert=True)
            return
        set_waiting_bukti(user.id, order_id, nomor)
        try:
            await query.delete_message()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=user.id,
            text="Silakan kirim FOTO bukti pembayaran kamu sekarang.\nOrder ID: #" + str(order_id) + "\n\nStatus kirim bukti berlaku 24 jam."
        )

    elif aksi == "selesai" and len(parts) == 3:
        if user.id != ADMIN_ID:
            await query.answer("Kamu bukan admin!", show_alert=True)
            return
        try:
            order_id = int(parts[1])
        except ValueError:
            await query.answer("Order tidak valid.", show_alert=True)
            return
        order = ambil_order(order_id)
        if not order:
            await safe_edit(query, "Order tidak ditemukan.")
            return
        # Data buyer diambil dari database, bukan dari callback (tidak bisa dipalsukan).
        uid, nama_asli, username_asli, paket, harga, status = order[0], order[1], order[2], order[3], order[4], order[5]
        bukti_file_id = order[6] if len(order) > 6 else None
        if status == "selesai":
            await safe_edit(query, "Order #" + str(order_id) + " sudah selesai sebelumnya.")
            return
        selesaikan_order(order_id)

        # Notif ke buyer dibungkus try: kalau buyer memblokir bot, proses lain tetap jalan.
        try:
            await context.bot.send_message(
                chat_id=uid,
                text="Pembayaran Dikonfirmasi!\nOrder #" + str(order_id) + " selesai.\nNomor WA Badak akan segera dikirim admin.\nTerima kasih!"
            )
        except Exception as e:
            print("Gagal kirim notif ke buyer", uid, ":", e)
        await safe_edit(query, "Order #" + str(order_id) + " selesai! Notifikasi terkirim ke user.")

        # Auto-post testimoni ke channel: FOTO bukti transfer + caption
        # tersensor (permintaan owner — bukti transfer ikut naik sebagai
        # bukti sosial toko). Nama & username di caption tetap disensor.
        # Kalau order tidak punya foto bukti, jatuh ke teks saja.
        nama_sensor = sensor_teks(nama_asli)
        username_sensor = sensor_teks(username_asli) if username_asli else "***"
        teks_testimoni = (
            "PEMBAYARAN BERHASIL!\n\n"
            "Nama: " + nama_sensor + "\n"
            "Username: @" + username_sensor + "\n\n"
            "Paket: " + paket + "\n"
            "Harga: " + rp(harga) + "\n\n"
            "Terima kasih sudah order di WA Badak Store!\n"
            "Order sekarang: t.me/" + BOT_USERNAME
        )
        try:
            if bukti_file_id:
                await context.bot.send_photo(
                    chat_id="@" + CHANNEL_TESTIMONI,
                    photo=bukti_file_id,
                    caption=teks_testimoni
                )
            else:
                await context.bot.send_message(
                    chat_id="@" + CHANNEL_TESTIMONI,
                    text=teks_testimoni
                )
        except Exception as e:
            print("Gagal post ke channel:", e)

    elif aksi == "otp_selesai" and len(parts) == 3:
        if user.id != ADMIN_ID:
            await query.answer("Kamu bukan admin!", show_alert=True)
            return
        try:
            otp_id = int(parts[1])
            uid = int(parts[2])
        except ValueError:
            await query.answer("Data tidak valid.", show_alert=True)
            return
        if ambil_status_otp(otp_id) is None:
            await safe_edit(query, "Request OTP tidak ditemukan.")
            return
        if ambil_status_otp(otp_id) == "selesai":
            await safe_edit(query, "OTP #" + str(otp_id) + " sudah selesai sebelumnya.")
            return
        selesaikan_otp(otp_id)
        try:
            await context.bot.send_message(chat_id=uid, text="Kode OTP sudah dikirim!\nSilakan cek WhatsApp kamu.")
        except Exception as e:
            print("Gagal kirim notif OTP ke user", uid, ":", e)
        await safe_edit(query, "OTP #" + str(otp_id) + " selesai! Notifikasi terkirim ke user.")

    else:
        # Callback tidak dikenal / hasil modifikasi: jangan sampai crash.
        await query.answer("Tombol tidak valid atau sudah kedaluwarsa.", show_alert=True)


async def ingatkan_bukti(context: ContextTypes.DEFAULT_TYPE):
    """Job berkala: ingatkan buyer yang sudah >1 jam belum kirim bukti transfer (sekali saja per order)."""
    for user_id, order_id in get_antrian_ingatkan():
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text="⏰ PENGINGAT ORDER #" + str(order_id) + "\n\nKamu belum mengirim foto bukti pembayaran untuk order ini.\nKalau sudah transfer, kirim FOTO buktinya di chat ini ya!\n\nKalau batal, abaikan saja pesan ini — status order akan hangus otomatis dalam 24 jam."
            )
        except Exception as e:
            print("Gagal kirim pengingat ke", user_id, ":", e)
        tandai_diingatkan(user_id)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Catat error handler agar tidak hilang diam-diam."""
    print("ERROR saat memproses update:", context.error)


def main():
    if TOKEN == "ISI_TOKEN_DISINI":
        print("PERINGATAN: TOKEN belum diisi! Isi lewat environment variable TOKEN.")
    if ADMIN_ID == 0:
        print("PERINGATAN: ADMIN_ID belum diisi! Fitur admin tidak akan bisa dipakai.")
    init_db()
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    for nomor in PAKET:
        app.add_handler(CommandHandler("beli" + nomor, buat_handler_beli(nomor)))
    app.add_handler(CommandHandler("minta_otp", minta_otp))
    app.add_handler(CommandHandler("statistik", statistik))
    app.add_handler(CommandHandler("riwayat", riwayat_admin))
    app.add_handler(CommandHandler("kirim", kirim_ke_user))
    app.add_handler(CommandHandler("broadcast", broadcast_admin))
    app.add_handler(CommandHandler("order", detail_order_admin))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.PHOTO, foto_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, pesan_handler))
    app.add_error_handler(error_handler)
    # Job pengingat bukti transfer tiap 30 menit (butuh job-queue; kalau tidak
    # tersedia, bot tetap jalan normal tanpa fitur ini).
    try:
        if app.job_queue is not None:
            app.job_queue.run_repeating(ingatkan_bukti, interval=1800, first=1800)
            print("Job pengingat bukti: aktif")
    except Exception as e:
        print("Job pengingat tidak aktif:", e)
    print("Bot berjalan...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

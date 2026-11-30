#!/usr/bin/env python3
"""
Discord Order Bot - order cards (Components V2 layout).

Card layout: title, "Order Details" section with thumbnail, Remaining / Price /
Order ID / Seller lines, buttons (Buy / Manage), footer. When stock hits 0 the
title becomes "Order Completed", a wide SOLD OUT banner appears and the Buy
button turns into a disabled "Sold Out" button.

Commands: /sell (optional image = thumbnail), /mystock
Env: DISCORD_TOKEN, DATABASE_URL (Postgres) required; LOG_CHANNEL_ID, PORT optional
"""

import asyncio
import io
import os
from contextlib import closing

import discord
import psycopg2
import psycopg2.extras
from discord import app_commands
from discord.ext import commands
from PIL import Image, ImageDraw, ImageFont

LOG_CHANNEL_ID = int(os.environ.get("LOG_CHANNEL_ID", "0")) or None
FOOTER = "Order bot"
BLUE = discord.Colour.from_rgb(31, 162, 255)   # matches the bot logo
ACCENT_OPEN = BLUE
ACCENT_DONE = BLUE

# ---------------------------------------------------------------- database
# Postgres (free Neon). DATABASE_URL must be set. A new connection per call so a
# suspended/idle database just wakes up on the next call.

DATABASE_URL = os.environ.get("DATABASE_URL", "")

def db():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor,
                            connect_timeout=15)
    return conn

def _run(sql, params=(), fetch=None):
    """fetch: None | 'one' | 'all' | 'rowcount'. Commits."""
    with closing(db()) as conn:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params)
            if fetch == "one":
                row = cur.fetchone()
                return _clean(row)
            if fetch == "all":
                return [_clean(r) for r in cur.fetchall()]
            if fetch == "rowcount":
                return cur.rowcount
    return None

def _clean(row):
    if row is None:
        return None
    row = dict(row)
    if row.get("thumb") is not None:
        row["thumb"] = bytes(row["thumb"])
    return row

def init_db():
    _run("""
        CREATE TABLE IF NOT EXISTS listings (
            id SERIAL PRIMARY KEY,
            guild_id BIGINT NOT NULL,
            channel_id BIGINT NOT NULL,
            message_id BIGINT,
            seller_id BIGINT NOT NULL,
            title TEXT NOT NULL,
            description TEXT,
            price TEXT NOT NULL,
            stock_total INTEGER NOT NULL,
            stock_left INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            thumb BYTEA,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""")
    _run("""
        CREATE TABLE IF NOT EXISTS orders (
            id SERIAL PRIMARY KEY,
            listing_id INTEGER NOT NULL REFERENCES listings(id),
            buyer_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""")

def get_listing(listing_id: int):
    return _run("SELECT * FROM listings WHERE id = %s", (listing_id,), "one")

def create_listing(guild_id, channel_id, seller_id, title, description, price, stock, thumb):
    row = _run(
        "INSERT INTO listings (guild_id, channel_id, seller_id, title, description, price,"
        " stock_total, stock_left, thumb) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (guild_id, channel_id, seller_id, title, description, price, stock, stock,
         psycopg2.Binary(thumb) if thumb else None), "one")
    return row["id"]

def open_listings_with_messages():
    return _run("SELECT * FROM listings WHERE message_id IS NOT NULL", (), "all")

def seller_open_listings(seller_id: int):
    return _run("SELECT * FROM listings WHERE seller_id = %s AND status = 'open' ORDER BY id DESC",
                (seller_id,), "all")

def set_message_id(listing_id: int, message_id: int):
    _run("UPDATE listings SET message_id = %s WHERE id = %s", (message_id, listing_id))

def adjust_stock(listing_id: int, delta: int):
    _run("UPDATE listings SET stock_left = LEAST(stock_total, GREATEST(0, stock_left + %s))"
         " WHERE id = %s", (delta, listing_id))

def take_one(listing_id: int) -> bool:
    """Atomically take one unit. Returns False if none left."""
    return _run("UPDATE listings SET stock_left = stock_left - 1 "
                "WHERE id = %s AND stock_left > 0 AND status = 'open'",
                (listing_id,), "rowcount") == 1

def set_price(listing_id: int, price: str):
    _run("UPDATE listings SET price = %s WHERE id = %s", (price, listing_id))

def set_status(listing_id: int, status: str):
    _run("UPDATE listings SET status = %s WHERE id = %s", (status, listing_id))

def record_order(listing_id: int, buyer_id: int) -> int:
    return _run("INSERT INTO orders (listing_id, buyer_id) VALUES (%s, %s) RETURNING id",
                (listing_id, buyer_id), "one")["id"]

# ---------------------------------------------------------------- images

def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()

def _centered(draw, xy_center, text, font, fill):
    box = draw.textbbox((0, 0), text, font=font)
    w, h = box[2] - box[0], box[3] - box[1]
    draw.text((xy_center[0] - w / 2 - box[0], xy_center[1] - h / 2 - box[1]),
              text, font=font, fill=fill)

def make_soldout_banner() -> bytes:
    w, h = 1000, 300
    img = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(img)
    for y in range(h):  # vertical dark purple gradient
        t = y / h
        d.line([(0, y), (w, y)], fill=(int(4 + 8 * t), int(14 + 40 * t), int(34 + 90 * t)))
    for i in range(4):  # soft frame lines around the text
        pad = 20 + i * 14
        d.rounded_rectangle([pad, 18 + i * 6, w - pad, h - 18 - i * 6], radius=40,
                            outline=(20 + i * 20, 110 + i * 25, 200 + i * 12), width=2)
    _centered(d, (w / 2, 112), "SOLD OUT", _font(110), (255, 255, 255))
    _centered(d, (w / 2, 215), "THIS ORDER IS NOW SOLD OUT!", _font(28), (150, 215, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()

def make_default_thumb() -> bytes:
    s = 256
    img = Image.new("RGB", (s, s), (8, 24, 56))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([10, 10, s - 10, s - 10], radius=30, outline=(31, 162, 255), width=6)
    d.rectangle([70, 100, 186, 190], outline=(150, 215, 255), width=6)   # box
    d.polygon([(70, 100), (128, 60), (186, 100)], outline=(150, 215, 255), width=6)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()

_BANNER = make_soldout_banner()
_DEFAULT_THUMB = make_default_thumb()

def card_files(row):
    files = [discord.File(io.BytesIO(row["thumb"] or _DEFAULT_THUMB), filename="thumb.png")]
    if is_sold_out(row):
        files.append(discord.File(io.BytesIO(_BANNER), filename="soldout.png"))
    return files

# ---------------------------------------------------------------- card

def is_sold_out(row) -> bool:
    return row["stock_left"] <= 0 or row["status"] != "open"

class ListingView(discord.ui.LayoutView):
    """The order card. Persistent: buttons carry the listing id in their custom_id."""

    def __init__(self, row):
        super().__init__(timeout=None)
        self.listing_id = row["id"]
        sold = is_sold_out(row)

        title = "Order Completed" if sold else "New Order"
        details = f"\u2570 **{row['title']}**"
        if row["description"]:
            details += f"\n{row['description']}"
        lines = (
            f"\u203a Remaining : **{row['stock_left']}/{row['stock_total']}**\n"
            f"\u203a Price : **{row['price']}**\n"
            f"\u203a Order ID : **#{row['id']}**\n"
            f"\u203a Seller : <@{row['seller_id']}>"
        )

        buy = discord.ui.Button(
            label="Sold Out" if sold else "Buy",
            style=discord.ButtonStyle.secondary if sold else discord.ButtonStyle.primary,
            emoji=None if sold else "\U0001F6D2",
            disabled=sold, custom_id=f"orderbot:buy:{row['id']}")
        buy.callback = self.on_buy
        manage = discord.ui.Button(
            label="Manage", style=discord.ButtonStyle.secondary,
            emoji="\u2699\uFE0F", custom_id=f"orderbot:manage:{row['id']}")
        manage.callback = self.on_manage

        children = [
            discord.ui.TextDisplay(f"## {title}"),
            discord.ui.Separator(),
            discord.ui.Section(
                discord.ui.TextDisplay(f"### \u203a Order Details\n{details}"),
                accessory=discord.ui.Thumbnail("attachment://thumb.png")),
            discord.ui.Separator(),
            discord.ui.TextDisplay(lines),
            discord.ui.Separator(),
        ]
        if sold:
            children += [
                discord.ui.MediaGallery(discord.MediaGalleryItem("attachment://soldout.png")),
                discord.ui.Separator(),
            ]
        children += [
            discord.ui.ActionRow(buy, manage),
            discord.ui.Separator(),
            discord.ui.TextDisplay(f"-# \u26A1 \u2022 {FOOTER}"),
        ]
        self.add_item(discord.ui.Container(*children, accent_colour=ACCENT_OPEN))

    async def on_buy(self, interaction: discord.Interaction):
        await interaction.response.defer()          # answer Discord inside 3 s
        row = await asyncio.to_thread(get_listing, self.listing_id)
        if not row or is_sold_out(row):
            await interaction.followup.send("Sorry, this item is sold out.", ephemeral=True)
            return
        is_admin = bool(getattr(interaction.user, "guild_permissions", None)
                        and interaction.user.guild_permissions.administrator)
        if interaction.user.id == row["seller_id"] and not is_admin:
            await interaction.followup.send(
                "You can't buy your own listing. Use Manage instead.", ephemeral=True)
            return
        if not await asyncio.to_thread(take_one, self.listing_id):
            await interaction.followup.send("Sorry, this item is sold out.", ephemeral=True)
            return
        order_id = await asyncio.to_thread(record_order, self.listing_id, interaction.user.id)
        row = await asyncio.to_thread(get_listing, self.listing_id)
        await interaction.edit_original_response(
            view=ListingView(row), attachments=card_files(row))
        tch = await create_ticket(interaction.guild, row, order_id, interaction.user) if interaction.guild else None
        link = (f" Your private ticket: {tch.mention}" if tch
                else " (Could not open a ticket channel, the seller will contact you.)")
        await interaction.followup.send(
            f"\u2705 Order placed for **{row['title']}** ({row['price']}). "
            f"Order #{order_id}.{link}", ephemeral=True)

        notice = (f"\U0001F6D2 New order #{order_id}: **{row['title']}** ({row['price']}) "
                  f"bought by {interaction.user.mention}. "
                  f"Remaining: {row['stock_left']}/{row['stock_total']}.")
        sent = False
        if LOG_CHANNEL_ID and interaction.guild:
            channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
            if channel:
                await channel.send(notice)
                sent = True
        if not sent and interaction.guild:
            seller = interaction.guild.get_member(row["seller_id"])
            if seller:
                try:
                    await seller.send(notice)
                except discord.Forbidden:
                    pass

    async def on_manage(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        row = await asyncio.to_thread(get_listing, self.listing_id)
        if not row:
            await interaction.followup.send("Listing not found.", ephemeral=True)
            return
        is_admin = bool(interaction.guild and interaction.user.guild_permissions.manage_guild)
        if interaction.user.id != row["seller_id"] and not is_admin:
            await interaction.followup.send(
                "Only the seller can manage this listing.", ephemeral=True)
            return
        await interaction.followup.send(
            f"Managing **{row['title']}** (#{row['id']}):",
            view=ManageView(self.listing_id), ephemeral=True)

# ---------------------------------------------------------------- manage panel

async def refresh_card(interaction: discord.Interaction, listing_id: int, note: str):
    """Interaction must already be deferred (ephemeral)."""
    row = await asyncio.to_thread(get_listing, listing_id)
    guild = interaction.guild
    channel = guild.get_channel(row["channel_id"]) if guild else None
    if channel and row["message_id"]:
        try:
            msg = channel.get_partial_message(row["message_id"])
            await msg.edit(view=ListingView(row), attachments=card_files(row))
        except discord.NotFound:
            pass
    await interaction.followup.send(note, ephemeral=True)

# ---------------------------------------------------------------- order tickets

def _ticket_ids(channel):
    m = _re.search(r"buyer:(\d+) seller:(\d+)", channel.topic or "")
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)

def _staff_roles(guild):
    return [r for r in (discord.utils.get(guild.roles, name="[OWNER]"),
                        discord.utils.get(guild.roles, name="[MOD]")) if r]

class TicketView(discord.ui.LayoutView):
    """Persistent view: one Close button, works in every order ticket."""

    def __init__(self, order_id=None, title="", price="", buyer_id=None, seller_id=None, closed=False):
        super().__init__(timeout=None)
        close = discord.ui.Button(label="Closed" if closed else "Close ticket",
                                  style=discord.ButtonStyle.secondary if closed else discord.ButtonStyle.primary,
                                  emoji="\U0001F512", disabled=closed, custom_id="orderbot:tclose")
        close.callback = self.on_close
        children = [
            discord.ui.TextDisplay(f"## \U0001F3AB Order #{order_id}" if order_id else "## \U0001F3AB Order ticket"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                f"\u203a Item : **{title}**\n\u203a Price : **{price}**\n"
                f"\u203a Order ID : **#{order_id}**\n\u203a Buyer : <@{buyer_id}>\n\u203a Seller : <@{seller_id}>"
                if order_id else "Order details are above."),
            discord.ui.Separator(),
            discord.ui.TextDisplay("Talk about this order here. The seller or staff can close the ticket when done."),
            discord.ui.ActionRow(close),
            discord.ui.Separator(),
            discord.ui.TextDisplay(f"-# \u26A1 \u2022 {FOOTER}"),
        ]
        self.add_item(discord.ui.Container(*children, accent_colour=BLUE))

    async def on_close(self, interaction: discord.Interaction):
        ch = interaction.channel
        buyer_id, seller_id = _ticket_ids(ch)
        u = interaction.user
        allowed = (u.id == seller_id or u.guild_permissions.administrator
                   or u.guild_permissions.manage_channels
                   or any(r in u.roles for r in _staff_roles(interaction.guild)))
        if not allowed:
            await interaction.response.send_message("Only the seller or staff can close this ticket.", ephemeral=True)
            return
        await interaction.response.defer()
        guild = interaction.guild
        try:
            archive = next((c for c in guild.categories if _key(c.name) == "archive"), None)
            if archive is None:
                archive = await guild.create_category(
                    "\U0001F5C4 Archive",
                    overwrites={guild.default_role: discord.PermissionOverwrite(view_channel=False)},
                    reason="order tickets")
            buyer = guild.get_member(buyer_id) if buyer_id else None
            if buyer:
                await ch.set_permissions(buyer, overwrite=None, reason="ticket closed")
            await ch.edit(name=ch.name.replace("order-", "closed-order-", 1) if ch.name.startswith("order-") else ch.name,
                          category=archive, reason="ticket closed")
            await interaction.followup.send(f"\U0001F512 Ticket closed by {u.mention}. Moved to the archive (staff only).")
        except Exception as e:
            await interaction.followup.send(f"Could not close: {e}", ephemeral=True)

async def create_ticket(guild, row, order_id, buyer):
    """Private channel for one order. Returns the channel or None (never breaks the purchase)."""
    try:
        cat = next((c for c in guild.categories if _key(c.name) == "tickets"), None)
        if cat is None:
            cat = await guild.create_category(
                "\U0001F3AB Tickets",
                overwrites={guild.default_role: discord.PermissionOverwrite(view_channel=False)},
                reason="order tickets")
        allow = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                            read_message_history=True, attach_files=True)
        over = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                      manage_channels=True, read_message_history=True)}
        over[buyer] = allow
        seller = guild.get_member(row["seller_id"])
        if seller:
            over[seller] = allow
        for r in _staff_roles(guild):
            over[r] = allow
        ch = await guild.create_text_channel(
            f"order-{order_id}", category=cat, overwrites=over,
            topic=f"order #{order_id} | buyer:{buyer.id} seller:{row['seller_id']}",
            reason="order ticket")
        await ch.send(
            view=TicketView(order_id, row["title"], row["price"], buyer.id, row["seller_id"]))
        return ch
    except Exception as e:
        print("ticket creation failed:", e, flush=True)
        return None


class RestockModal(discord.ui.Modal, title="Restock"):
    amount = discord.ui.TextInput(label="Add how many units?", placeholder="e.g. 10",
                                  min_length=1, max_length=6)

    def __init__(self, listing_id: int):
        super().__init__()
        self.listing_id = listing_id

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if not self.amount.value.isdigit():
            await interaction.followup.send("Amount must be a number.", ephemeral=True)
            return
        n = int(self.amount.value)
        await asyncio.to_thread(adjust_stock, self.listing_id, n)
        row = await asyncio.to_thread(get_listing, self.listing_id)
        if row["status"] == "closed" and row["stock_left"] > 0:
            await asyncio.to_thread(set_status, self.listing_id, "open")
        await refresh_card(interaction, self.listing_id, f"Restocked +{n}.")

class PriceModal(discord.ui.Modal, title="Edit price"):
    price = discord.ui.TextInput(label="New price", placeholder="e.g. 50 EGP", max_length=50)

    def __init__(self, listing_id: int):
        super().__init__()
        self.listing_id = listing_id

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await asyncio.to_thread(set_price, self.listing_id, self.price.value.strip())
        await refresh_card(interaction, self.listing_id,
                           f"Price updated to {self.price.value.strip()}.")

class ManageView(discord.ui.View):
    def __init__(self, listing_id: int):
        super().__init__(timeout=300)
        self.listing_id = listing_id

    @discord.ui.button(label="Restock", style=discord.ButtonStyle.success, emoji="\U0001F4E6")
    async def restock(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(RestockModal(self.listing_id))

    @discord.ui.button(label="Edit price", style=discord.ButtonStyle.primary, emoji="\U0001F4B2")
    async def edit_price(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PriceModal(self.listing_id))

    @discord.ui.button(label="Close listing", style=discord.ButtonStyle.danger, emoji="\U0001F6D1")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        await asyncio.to_thread(set_status, self.listing_id, "closed")
        await refresh_card(interaction, self.listing_id, "Listing closed.")

# ---------------------------------------------------------------- bot

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

async def start_health_server():
    """Tiny HTTP endpoint so a free web host and an external pinger keep it awake."""
    from aiohttp import web
    app = web.Application()

    async def ok(_request):
        return web.Response(text="ok")

    app.router.add_get("/", ok)
    app.router.add_get("/health", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", "8080")))
    await site.start()
    asyncio.create_task(_watchdog())

async def _watchdog():
    """If the Discord connection stays down for ~5 minutes, exit so the host restarts the bot."""
    bad = 0
    while True:
        await asyncio.sleep(60)
        if bot.is_ready() and not bot.is_closed():
            bad = 0
        else:
            bad += 1
            print("watchdog: bot not ready", bad, flush=True)
            if bad >= 5:
                print("watchdog: restarting process", flush=True)
                os._exit(1)

@bot.event
async def setup_hook():
    await start_health_server()

async def remove_voice(guild):
    """Approved by the owner: remove the Voice category with [MAIN] and [MUSIC]. Private Call is kept."""
    for cat in list(guild.categories):
        if _key(cat.name) == "voicechannels":
            for ch in list(cat.channels):
                if _key(ch.name) in ("main", "music"):
                    try:
                        await ch.delete(reason="owner asked: remove voice")
                        print("removed voice channel", ch.name, flush=True)
                    except Exception as e:
                        print("voice remove failed", ch.name, e, flush=True)
            fresh = guild.get_channel(cat.id)
            if fresh is not None and not fresh.channels:
                try:
                    await fresh.delete(reason="owner asked: remove voice")
                    print("removed category", cat.name, flush=True)
                except Exception as e:
                    print("voice category remove failed", e, flush=True)

async def make_private_category(guild):
    """Owner-only category: hidden from everyone, visible to the server owner and the bot."""
    owner = guild.get_member(guild.owner_id) or await guild.fetch_member(guild.owner_id)
    over = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
            owner: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                               read_message_history=True, attach_files=True)}
    cat = await guild.create_category("\U0001F464 Ahmed Only", overwrites=over, reason="owner asked")
    for name in ("\U0001F512\u30fbnotes", "\U0001F4CC\u30fbtodo"):
        await guild.create_text_channel(name, category=cat, overwrites=over, reason="owner asked")
    print("created Ahmed Only for owner id", guild.owner_id, owner, flush=True)

_SYNCED = False

@bot.event
async def on_guild_join(guild):
    bot.tree.copy_global_to(guild=guild)
    try:
        synced = await bot.tree.sync(guild=guild)
        print("joined + synced to", guild.name, guild.id, [c.name for c in synced], flush=True)
    except Exception as e:
        print("join sync failed", guild.id, e, flush=True)

@bot.event
async def on_ready():
    rows = await asyncio.to_thread(open_listings_with_messages)
    for row in rows:
        bot.add_view(ListingView(row), message_id=row["message_id"])
    try:
        bot.add_view(TicketView())
    except Exception as e:
        print("ticket view register failed", e, flush=True)
    global _SYNCED
    if not _SYNCED:
        _SYNCED = True
        # guild-scoped sync: shows instantly and replaces any stale old commands (e.g. /setup)
        for g in bot.guilds:
            bot.tree.copy_global_to(guild=g)
            try:
                synced = await bot.tree.sync(guild=g)
                print("synced to", g.name, [c.name for c in synced], flush=True)
            except Exception as e:
                print("guild sync failed", g.id, e, flush=True)
        def _once(k):
            _run("CREATE TABLE IF NOT EXISTS one_shot (k TEXT PRIMARY KEY)")
            return _run("INSERT INTO one_shot (k) VALUES (%s) ON CONFLICT DO NOTHING", (k,),
                        fetch="rowcount")
        if await asyncio.to_thread(_once, "remove_voice2"):   # runs only the first time
            for g in bot.guilds:
                await remove_voice(g)
        if await asyncio.to_thread(_once, "restore_private_call"):
            for g in bot.guilds:
                try:
                    staff = next((c for c in g.categories if _key(c.name) == "staffonly"), None)
                    if staff and not any(isinstance(c, discord.VoiceChannel) and _key(c.name) == "privatecall"
                                         for c in g.channels):
                        vc = await g.create_voice_channel("\U0001F512 Private Call", category=staff,
                                                           reason="restore (kept by owner)")
                        print("restored Private Call", vc.id, flush=True)
                    for c in list(g.categories):
                        if _key(c.name) == "voicechannels" and not c.channels:
                            await c.delete(reason="owner asked: remove voice")
                            print("removed empty Voice category", flush=True)
                except Exception as e:
                    print("restore failed", e, flush=True)
        if await asyncio.to_thread(_once, "remove_voice_cat2"):
            for g in bot.guilds:
                try:
                    chans = await g.fetch_channels()
                    for c in chans:
                        if isinstance(c, discord.CategoryChannel) and _key(c.name) == "voicechannels":
                            kids = [x for x in chans if x.category_id == c.id]
                            if kids:
                                print("Voice category not empty, kept:", [k.name for k in kids], flush=True)
                            else:
                                await c.delete(reason="owner asked: remove voice")
                                print("removed empty Voice category (forced)", flush=True)
                except Exception as e:
                    print("voice category removal failed", e, flush=True)
        if await asyncio.to_thread(_once, "ahmed_only"):
            for g in bot.guilds:
                try:
                    await make_private_category(g)
                except Exception as e:
                    print("ahmed only failed", e, flush=True)
        try:   # remove global copies (no duplicates); tree stays intact for later joins
            await bot.http.bulk_upsert_global_commands(bot.application_id, [])
        except Exception as e:
            print("global clear failed", e, flush=True)
    for g in bot.guilds:   # read-only dump of the channel structure to the log
        print("STRUCTURE", g.name, g.id, "members", g.member_count, flush=True)
        for ch in sorted(g.channels, key=lambda c: (c.category.position if c.category else -1, c.category_id or 0, c.position)):
            if isinstance(ch, discord.CategoryChannel):
                print(f"STRUCTURE CAT [{ch.position}] {ch.name}", flush=True)
                continue
            last = ""
            lm = getattr(ch, "last_message_id", None)
            if lm:
                last = discord.utils.snowflake_time(lm).strftime("%Y-%m-%d")
            print(f"STRUCTURE   {type(ch).__name__[:5]} #{ch.name} | cat={ch.category.name if ch.category else '-'} | last_msg={last or 'none'}", flush=True)
        print("STRUCTURE ROLES", [r.name for r in g.roles], flush=True)
    print(f"Logged in as {bot.user} ({bot.user.id}); {len(rows)} card(s) re-attached.", flush=True)

@bot.tree.command(name="sell", description="Create a new order card for something you're selling")
@app_commands.describe(
    title="1) Item name, e.g. Showstopper",
    price="2) Price with a number, e.g. 165 EGP",
    stock="3) How many units are for sale (a number), e.g. 5",
    description="Optional extra details",
    image="Optional thumbnail image",
)
async def sell(interaction: discord.Interaction, title: str, price: str, stock: int,
               description: str = "", image: discord.Attachment = None):
    if stock < 1:
        await interaction.response.send_message("Stock must be at least 1.", ephemeral=True)
        return
    if not any(ch.isdigit() for ch in price):
        await interaction.response.send_message(
            "The price needs a number, e.g. `165 EGP`. Fields: title = item name, "
            "price = amount, stock = how many units. Please run /sell again.", ephemeral=True)
        return
    await interaction.response.defer()
    thumb = None
    if image is not None:
        if not (image.content_type or "").startswith("image/") or image.size > 8_000_000:
            await interaction.followup.send("Image must be a picture under 8 MB.", ephemeral=True)
            return
        thumb = await image.read()
    listing_id = await asyncio.to_thread(
        create_listing, interaction.guild_id, interaction.channel_id, interaction.user.id,
        title.strip(), description.strip(), price.strip(), stock, thumb)
    row = await asyncio.to_thread(get_listing, listing_id)
    msg = await interaction.followup.send(view=ListingView(row), files=card_files(row), wait=True)
    await asyncio.to_thread(set_message_id, listing_id, msg.id)

@bot.tree.command(name="mystock", description="List your open listings")
async def mystock(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    rows = await asyncio.to_thread(seller_open_listings, interaction.user.id)
    if not rows:
        await interaction.followup.send("You have no open listings.", ephemeral=True)
        return
    lines = [f"#{r['id']} \u2014 **{r['title']}** ({r['price']}) \u2014 "
             f"{r['stock_left']}/{r['stock_total']} left" for r in rows]
    await interaction.followup.send("\n".join(lines), ephemeral=True)

# ---------------------------------------------------------------- server setup

WELCOME_TEXT = (
    "## Welcome\n"
    "This is a trusted marketplace. Browse the **#orders** channel to see what's for sale and "
    "press **Buy** on a card to place an order. Need help? Open **#support**.\n"
    "Please read **#rules** first."
)
RULES_TEXT = (
    "## Rules\n"
    "1. Be respectful to everyone.\n"
    "2. Only buy and sell inside this server, through the order cards.\n"
    "3. No scams, fake listings or spam. Sellers must deliver what they list.\n"
    "4. Never share passwords or payment details in public channels.\n"
    "5. Staff decisions are final. Ask in **#support** if something is unclear."
)

import re as _re

def _key(n):
    return _re.sub(r"[^a-z0-9]+", "", n.lower())

# Approved final structure (category key -> new category name, channels in order)
CATS = [
    ("important", "📜 Important", [("announcement", "📢・announcements"), ("rules", "📜・rules")]),
    ("shop", "🛒 Shop", [("orders", "🛒・orders")]),
    ("chatting", "💬 Chatting", [("generalchat", "💬・general-chat"), ("botcommands", "🤖・bot-commands"),
                                 ("testbot", "🧪・test-bot")]),
    ("staffonly", "💼 Staff Only", [("privte", "🔒・private"), ("private", "🔒・private"),
                                    ("botlogs", "🧾・bot-logs"), ("stash", "📦・stash"),
                                    ("ticketlog", "🧰・ticket-log"), ("privatecall", "🔒・private-call")]),
]

@bot.tree.command(name="setup_server",
                  description="Tidy this server into the approved structure (renames, moves, 3 empty removals)")
@app_commands.describe(apply="False = only show the plan")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def setup_server(interaction: discord.Interaction, apply: bool = True):
    guild = interaction.guild
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("Administrators only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    me = guild.me
    if apply and not me.guild_permissions.administrator and not (
            me.guild_permissions.manage_channels and me.guild_permissions.manage_roles):
        await interaction.followup.send(
            "I need Administrator (or Manage Channels + Manage Roles). Give my role that and run again.",
            ephemeral=True)
        return
    log = []

    async def step(desc, coro):
        log.append(("DONE " if apply else "WILL ") + desc)
        if apply:
            try:
                return await coro
            except Exception as e:
                log.append(f"  failed: {e}")
        else:
            coro.close()
        return None

    def find_cat(k):
        return next((c for c in guild.categories if _key(c.name) == k), None)

    def find_ch(k, cat=None):
        for ch in guild.channels:
            if isinstance(ch, discord.CategoryChannel):
                continue
            if _key(ch.name) == k and (cat is None or (ch.category and _key(ch.category.name) == cat)):
                return ch
        return None

    # Remove only EMPTY leftovers (never anything with messages)
    staff_rules = find_ch("rules", "staffonly")
    pictures = find_ch("pictures")
    for ch in (staff_rules, pictures):
        if ch is not None:
            if isinstance(ch, discord.TextChannel) and ch.last_message_id is None:
                await step(f"remove empty #{ch.name}", ch.delete(reason="tidy (approved, empty)"))
            else:
                log.append(f"kept #{ch.name} (it has messages)")

    owner_role = discord.utils.get(guild.roles, name="[OWNER]")
    everyone = guild.default_role
    ro = discord.PermissionOverwrite(view_channel=True, send_messages=False,
                                     add_reactions=True, read_message_history=True)
    post = discord.PermissionOverwrite(send_messages=True)

    cat_objs = {}
    for ck, cname, chans in CATS:
        cat = find_cat(ck)
        if cat is None:
            cat = await step(f"create category {cname}", guild.create_category(cname, reason="tidy"))
        elif cat.name != cname:
            await step(f'rename category "{cat.name}" -> "{cname}"', cat.edit(name=cname, reason="tidy"))
        cat_objs[ck] = cat

    for ck, cname, chans in CATS:
        cat = cat_objs.get(ck)
        done_names = set()
        for k, new in chans:
            if new in done_names:
                continue
            ch = find_ch(k, ck if k == "rules" else None)
            if ch is None and k == "rules":
                ch = find_ch("rules", "important")
            if ch is None:
                if k == "orders":
                    over = {everyone: ro}
                    if owner_role:
                        over[owner_role] = post
                    await step(f"create {new}", guild.create_text_channel(
                        new, category=cat, overwrites=over,
                        topic="Order cards. Press Buy to order.", reason="tidy"))
                    done_names.add(new)
                continue
            done_names.add(new)
            kwargs = {}
            if ch.name != new:
                kwargs["name"] = new
            if cat is not None and ch.category_id != cat.id:
                kwargs["category"] = cat
            if kwargs:
                fresh = ch.last_message_id is None
                r = await step(f"#{ch.name} -> {new} in {cname}", ch.edit(reason="tidy", **kwargs))
                if apply and k == "rules" and fresh and isinstance(ch, discord.TextChannel):
                    try:
                        await ch.send(RULES_TEXT)
                    except Exception:
                        pass

    # Remove the Tickets category only if now empty
    tickets = find_cat("tickets")
    if tickets is not None:
        if apply:
            await asyncio.sleep(3)
        await step('remove category "Tickets" if empty after the moves', _delete_if_empty(tickets))

    # Order categories
    if apply:
        for pos, (ck, _, _) in enumerate(CATS):
            c = cat_objs.get(ck)
            if c:
                try:
                    await c.edit(position=pos, reason="tidy")
                except Exception as e:
                    log.append(f"  reorder failed: {e}")
    else:
        log.append("WILL order categories: Important, Shop, Chatting, Voice, Staff Only")
    head = "Plan only (nothing changed).\n" if not apply else "Done.\n"
    await interaction.followup.send((head + "\n".join(log))[:1900], ephemeral=True)

async def _delete_if_empty(cat):
    fresh = cat.guild.get_channel(cat.id)
    if fresh and not [c for c in cat.guild.channels
                      if not isinstance(c, discord.CategoryChannel) and c.category_id == cat.id]:
        await fresh.delete(reason="tidy (empty)")
    else:
        raise RuntimeError("not empty, kept it")

def main():
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN env var is not set.")
    if not DATABASE_URL:
        raise SystemExit("DATABASE_URL env var is not set.")
    init_db()
    bot.run(token)

if __name__ == "__main__":
    main()

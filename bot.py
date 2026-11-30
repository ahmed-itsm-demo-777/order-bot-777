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
        if interaction.user.id == row["seller_id"]:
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
        await interaction.followup.send(
            f"\u2705 Order placed for **{row['title']}** ({row['price']}). "
            f"Order #{order_id}. The seller has been notified.", ephemeral=True)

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

@bot.event
async def setup_hook():
    await start_health_server()

@bot.event
async def on_ready():
    rows = await asyncio.to_thread(open_listings_with_messages)
    for row in rows:
        bot.add_view(ListingView(row), message_id=row["message_id"])
    await bot.tree.sync()
    print(f"Logged in as {bot.user} ({bot.user.id}); {len(rows)} card(s) re-attached.", flush=True)

@bot.tree.command(name="sell", description="Create a new order card for something you're selling")
@app_commands.describe(
    title="Item title",
    price="Price, e.g. 165 EGP",
    stock="How many units are available",
    description="Optional extra details",
    image="Optional thumbnail image",
)
async def sell(interaction: discord.Interaction, title: str, price: str, stock: int,
               description: str = "", image: discord.Attachment = None):
    if stock < 1:
        await interaction.response.send_message("Stock must be at least 1.", ephemeral=True)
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

@bot.tree.command(name="setup_server",
                  description="Create the standard shop channels and roles (admins only, never deletes)")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def setup_server(interaction: discord.Interaction):
    guild = interaction.guild
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("Administrators only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    me = guild.me
    need = ["manage_channels", "manage_roles"]
    missing = [p for p in need if not getattr(me.guild_permissions, p)]
    if missing and not me.guild_permissions.administrator:
        await interaction.followup.send(
            "I'm missing permissions: " + ", ".join(missing) +
            ". Give my role Administrator (Server Settings > Roles) and run /setup_server again.",
            ephemeral=True)
        return

    log = []

    async def get_role(name, colour, hoist=False, perms=None):
        role = discord.utils.get(guild.roles, name=name)
        if role:
            log.append(f"role {name}: kept")
            return role
        role = await guild.create_role(
            name=name, colour=colour, hoist=hoist, mentionable=True,
            permissions=perms or discord.Permissions.none(), reason="shop setup")
        log.append(f"role {name}: created")
        return role

    owner = await get_role("Owner", BLUE, hoist=True)
    seller = await get_role("Seller", discord.Colour.from_rgb(60, 190, 255), hoist=True)
    customer = await get_role("Customer", discord.Colour.from_rgb(120, 200, 245))

    everyone = guild.default_role
    ro = discord.PermissionOverwrite(view_channel=True, send_messages=False,
                                     add_reactions=True, read_message_history=True)
    open_chat = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                            read_message_history=True, attach_files=True)
    staff_post = discord.PermissionOverwrite(send_messages=True)

    async def get_category(name):
        cat = discord.utils.get(guild.categories, name=name)
        if cat:
            log.append(f"category {name}: kept")
            return cat
        cat = await guild.create_category(name, reason="shop setup")
        log.append(f"category {name}: created")
        return cat

    async def get_channel(name, category, overwrites, topic, first_message=None):
        ch = discord.utils.get(guild.text_channels, name=name)
        if ch:
            log.append(f"#{name}: kept")
            return ch
        ch = await guild.create_text_channel(
            name, category=category, overwrites=overwrites, topic=topic, reason="shop setup")
        log.append(f"#{name}: created")
        if first_message:
            await ch.send(first_message)
        return ch

    info = await get_category("INFORMATION")
    shop = await get_category("SHOP")
    help_cat = await get_category("SUPPORT")

    ro_over = {everyone: ro, owner: staff_post}
    await get_channel("welcome", info, ro_over, "Start here", WELCOME_TEXT)
    await get_channel("rules", info, ro_over, "Server rules", RULES_TEXT)
    await get_channel("announcements", info, ro_over, "News and updates")
    orders_over = {everyone: ro, seller: staff_post, owner: staff_post}
    await get_channel("orders", shop, orders_over,
                      "Sellers post order cards with /sell. Press Buy to order.")
    await get_channel("support", help_cat, {everyone: open_chat}, "Questions and help")
    await get_channel("test-bot", help_cat, {}, "Bot testing")  # kept if it already exists

    try:
        await interaction.user.add_roles(owner, reason="shop setup")
        log.append("gave you the Owner role")
    except discord.Forbidden:
        log.append("could not give you the Owner role (move my role above it)")

    await interaction.followup.send("Done.\n" + "\n".join(log), ephemeral=True)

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

#!/usr/bin/env python3
"""
Discord Order Bot (Fusionhub-style order cards)
- Sellers create listings with /sell: the bot posts an order card embed with
  title, price, remaining stock (e.g. 3/55), order ID, seller mention,
  a Buy button and a Manage button (seller/admins only).
- Buyers press Buy: stock decrements, an order is recorded, seller is notified.
- When stock reaches 0 the card flips to a SOLD OUT state.
- Listings and orders persist in shop.db (SQLite), so restarts are safe.

Env: DISCORD_TOKEN must be set.
"""

import os
import re
import sqlite3
from contextlib import closing

import discord
from discord import app_commands
from discord.ext import commands

DB_PATH = os.environ.get("SHOP_DB", "shop.db")
LOG_CHANNEL_ID = int(os.environ.get("LOG_CHANNEL_ID", "0")) or None

# ---------------------------------------------------------------- database

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with closing(db()) as conn, conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS listings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER,
            seller_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT,
            price TEXT NOT NULL,
            stock_total INTEGER NOT NULL,
            stock_left INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',   -- open | closed
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            listing_id INTEGER NOT NULL REFERENCES listings(id),
            buyer_id INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """)

def get_listing(listing_id: int):
    with closing(db()) as conn:
        return conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()

def get_listing_by_message(message_id: int):
    with closing(db()) as conn:
        return conn.execute("SELECT * FROM listings WHERE message_id = ?", (message_id,)).fetchone()

def set_message_id(listing_id: int, message_id: int):
    with closing(db()) as conn, conn:
        conn.execute("UPDATE listings SET message_id = ? WHERE id = ?", (message_id, listing_id))

def adjust_stock(listing_id: int, delta: int):
    with closing(db()) as conn, conn:
        conn.execute(
            "UPDATE listings SET stock_left = MIN(stock_total, MAX(0, stock_left + ?)) WHERE id = ?",
            (delta, listing_id))

def set_price(listing_id: int, price: str):
    with closing(db()) as conn, conn:
        conn.execute("UPDATE listings SET price = ? WHERE id = ?", (price, listing_id))

def set_status(listing_id: int, status: str):
    with closing(db()) as conn, conn:
        conn.execute("UPDATE listings SET status = ? WHERE id = ?", (status, listing_id))

def record_order(listing_id: int, buyer_id: int) -> int:
    with closing(db()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO orders (listing_id, buyer_id) VALUES (?, ?)", (listing_id, buyer_id))
        return cur.lastrowid

def order_count(listing_id: int) -> int:
    with closing(db()) as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM orders WHERE listing_id = ?", (listing_id,)).fetchone()["c"]

# ---------------------------------------------------------------- embed

def listing_embed(row) -> discord.Embed:
    sold_out = row["stock_left"] <= 0 or row["status"] != "open"
    color = discord.Color.red() if sold_out else discord.Color.blurple()
    title = row["title"] if not sold_out else f"{row['title']}  |  SOLD OUT"
    embed = discord.Embed(title=title, description=row["description"] or None, color=color)
    embed.add_field(name="Price", value=row["price"], inline=True)
    embed.add_field(name="Remaining", value=f"{row['stock_left']}/{row['stock_total']}", inline=True)
    embed.add_field(name="Order ID", value=f"#{row['id']}", inline=True)
    embed.add_field(name="Seller", value=f"<@{row['seller_id']}>", inline=True)
    embed.add_field(name="Orders", value=str(order_count(row["id"])), inline=True)
    if sold_out:
        embed.set_footer(text="This item is sold out")
    else:
        embed.set_footer(text="Press Buy to place your order")
    return embed

# ---------------------------------------------------------------- views

class RestockModal(discord.ui.Modal, title="Restock"):
    amount = discord.ui.TextInput(label="Add how many units?", placeholder="e.g. 10",
                                  min_length=1, max_length=6)

    def __init__(self, listing_id: int):
        super().__init__()
        self.listing_id = listing_id

    async def on_submit(self, interaction: discord.Interaction):
        if not self.amount.value.isdigit():
            await interaction.response.send_message("Amount must be a number.", ephemeral=True)
            return
        adjust_stock(self.listing_id, int(self.amount.value))
        await refresh_card(interaction, self.listing_id,
                           note=f"Restocked +{int(self.amount.value)}.")

class PriceModal(discord.ui.Modal, title="Edit price"):
    price = discord.ui.TextInput(label="New price", placeholder="e.g. 50 EGP", max_length=50)

    def __init__(self, listing_id: int):
        super().__init__()
        self.listing_id = listing_id

    async def on_submit(self, interaction: discord.Interaction):
        set_price(self.listing_id, self.price.value.strip())
        await refresh_card(interaction, self.listing_id,
                           note=f"Price updated to {self.price.value.strip()}.")

class ManageView(discord.ui.View):
    """Ephemeral manage panel shown to the seller."""

    def __init__(self, listing_id: int):
        super().__init__(timeout=300)
        self.listing_id = listing_id

    @discord.ui.button(label="Restock", style=discord.ButtonStyle.success, emoji="📦")
    async def restock(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(RestockModal(self.listing_id))

    @discord.ui.button(label="Edit price", style=discord.ButtonStyle.primary, emoji="💲")
    async def edit_price(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PriceModal(self.listing_id))

    @discord.ui.button(label="Close listing", style=discord.ButtonStyle.danger, emoji="🛑")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        set_status(self.listing_id, "closed")
        await refresh_card(interaction, self.listing_id, note="Listing closed.")

class ListingView(discord.ui.View):
    """The persistent card view: Buy + Manage."""

    def __init__(self, listing_id: int, sold_out: bool = False):
        super().__init__(timeout=None)
        self.listing_id = listing_id
        self.buy.disabled = sold_out

    @discord.ui.button(label="Buy", style=discord.ButtonStyle.success,
                       emoji="🛒", custom_id="orderbot:buy")
    async def buy(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = get_listing(self.listing_id)
        if not row or row["status"] != "open" or row["stock_left"] <= 0:
            await interaction.response.send_message("Sorry, this item is sold out.",
                                                    ephemeral=True)
            return
        if interaction.user.id == row["seller_id"]:
            await interaction.response.send_message(
                "You can't buy your own listing. Use Manage instead.", ephemeral=True)
            return
        adjust_stock(self.listing_id, -1)
        order_id = record_order(self.listing_id, interaction.user.id)
        row = get_listing(self.listing_id)
        await refresh_card_message(interaction, row)

        await interaction.followup.send(
            f"✅ Order placed for **{row['title']}** ({row['price']}). "
            f"Order #{order_id}. The seller has been notified.", ephemeral=True)

        seller = interaction.guild.get_member(row["seller_id"]) if interaction.guild else None
        notice = (f"🛒 New order #{order_id}: **{row['title']}** ({row['price']}) "
                  f"bought by {interaction.user.mention}. "
                  f"Remaining: {row['stock_left']}/{row['stock_total']}.")
        logged = False
        if LOG_CHANNEL_ID and interaction.guild:
            channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
            if channel:
                await channel.send(notice)
                logged = True
        if not logged and seller:
            try:
                await seller.send(notice)
            except discord.Forbidden:
                pass

    @discord.ui.button(label="Manage", style=discord.ButtonStyle.secondary,
                       emoji="⚙️", custom_id="orderbot:manage")
    async def manage(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = get_listing(self.listing_id)
        if not row:
            await interaction.response.send_message("Listing not found.", ephemeral=True)
            return
        is_admin = (interaction.guild and interaction.user.guild_permissions.manage_guild)
        if interaction.user.id != row["seller_id"] and not is_admin:
            await interaction.response.send_message(
                "Only the seller can manage this listing.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"Managing **{row['title']}** (#{row['id']}):", view=ManageView(self.listing_id),
            ephemeral=True)

async def refresh_card_message(interaction: discord.Interaction, row):
    sold_out = row["stock_left"] <= 0 or row["status"] != "open"
    await interaction.response.edit_message(
        embed=listing_embed(row), view=ListingView(row["id"], sold_out))

async def refresh_card(interaction: discord.Interaction, listing_id: int, note: str):
    """After a manage action: update the card message and confirm ephemerally."""
    row = get_listing(listing_id)
    guild = interaction.guild
    channel = guild.get_channel(row["channel_id"]) if guild else None
    if channel and row["message_id"]:
        try:
            msg = await channel.fetch_message(row["message_id"])
            sold_out = row["stock_left"] <= 0 or row["status"] != "open"
            await msg.edit(embed=listing_embed(row), view=ListingView(row["id"], sold_out))
        except discord.NotFound:
            pass
    if interaction.response.is_done():
        await interaction.followup.send(note, ephemeral=True)
    else:
        await interaction.response.send_message(note, ephemeral=True)

# ---------------------------------------------------------------- bot

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)

async def start_health_server():
    """Tiny HTTP endpoint so a free web host (Render) and an external pinger keep it awake."""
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
    # Re-attach views to cards from before a restart
    with closing(db()) as conn:
        rows = conn.execute("SELECT * FROM listings WHERE message_id IS NOT NULL").fetchall()
    for row in rows:
        sold_out = row["stock_left"] <= 0 or row["status"] != "open"
        bot.add_view(ListingView(row["id"], sold_out))
    await bot.tree.sync()
    print(f"Logged in as {bot.user} ({bot.user.id}); {len(rows)} listing view(s) re-attached.")

@bot.tree.command(name="sell", description="Create a new order card for something you're selling")
@app_commands.describe(
    title="Item title",
    price="Price, e.g. 50 EGP",
    stock="How many units are available",
    description="Optional extra details",
)
async def sell(interaction: discord.Interaction, title: str, price: str, stock: int,
               description: str = ""):
    if stock < 1:
        await interaction.response.send_message("Stock must be at least 1.", ephemeral=True)
        return
    with closing(db()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO listings (guild_id, channel_id, seller_id, title, description, price,"
            " stock_total, stock_left) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (interaction.guild_id, interaction.channel_id, interaction.user.id,
             title.strip(), description.strip(), price.strip(), stock, stock))
        listing_id = cur.lastrowid
    row = get_listing(listing_id)
    await interaction.response.send_message(
        embed=listing_embed(row), view=ListingView(listing_id, sold_out=False))
    msg = await interaction.original_response()
    set_message_id(listing_id, msg.id)

@bot.tree.command(name="mystock", description="List your open listings")
async def mystock(interaction: discord.Interaction):
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT * FROM listings WHERE seller_id = ? AND status = 'open' ORDER BY id DESC",
            (interaction.user.id,)).fetchall()
    if not rows:
        await interaction.response.send_message("You have no open listings.", ephemeral=True)
        return
    lines = [f"#{r['id']} — **{r['title']}** ({r['price']}) — {r['stock_left']}/{r['stock_total']} left"
             for r in rows]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)

def main():
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN env var is not set.")
    init_db()
    bot.run(token)

if __name__ == "__main__":
    main()

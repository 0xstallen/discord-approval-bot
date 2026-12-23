"""Discord adapter for the approval workflow.

Run with:  python -m bot.bot
Requires DISCORD_TOKEN and role IDs in the environment (see .env.example).

All state lives in SQLite (bot.state.WorkflowDB); Discord is just the UI.
Every interaction uses its unique interaction.id as an idempotency key, so a
double click or a replayed interaction can never apply a transition twice.
"""
from __future__ import annotations

import logging
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import tasks

from .config import Config
from .state import ACTIVE_STATES, Item, WorkflowDB, WorkflowError, utcnow

log = logging.getLogger("approval-bot")


def role_of(member: discord.abc.User | discord.Member, config: Config, item: Item | None = None) -> str:
    ids = {r.id for r in getattr(member, "roles", [])}
    if ids & config.owner_role_ids:
        return "owner"
    if ids & config.manager_role_ids:
        return "manager"
    if item is not None and str(member.id) == str(item.assignee_id):
        return "assignee"
    return "member"


def error_text(exc: WorkflowError) -> str:
    if exc.code == "stale":
        return f"⚠️ {exc.message}"
    if exc.code == "forbidden":
        return f"🔒 {exc.message}"
    return f"❌ {exc.message}"


class ApprovalView(discord.ui.View):
    """Owner approval buttons bound to one (item, version, token)."""

    def __init__(self, bot: "ApprovalBot", item: Item):
        super().__init__(timeout=None)
        self.bot = bot
        self.item_id = item.id
        self.version = item.version
        self.token = item.approval_token
        self.approve_button.custom_id = f"owner:approve:{item.id}:{item.version}"
        self.revise_button.custom_id = f"owner:revise:{item.id}:{item.version}"
        self.revise_button.label = "Send back"

    async def _decide(self, interaction: discord.Interaction, approved: bool) -> None:
        await interaction.response.defer(ephemeral=True)
        role = role_of(interaction.user, self.bot.config)
        try:
            item, applied = self.bot.db.owner_review(
                self.item_id,
                str(interaction.user),
                role,
                approved=approved,
                expected_version=self.version,
                approval_token=self.token,
                action_key=f"interaction:{interaction.id}",
            )
        except WorkflowError as exc:
            await interaction.followup.send(error_text(exc), ephemeral=True)
            if exc.code == "stale":
                self._disable()
                await interaction.message.edit(view=self)
            return

        if not applied:
            await interaction.followup.send("Already handled — no duplicate action applied.", ephemeral=True)
            return

        self._disable()
        label = "✅ Approved by owner" if approved else "↩️ Sent back by owner"
        await interaction.message.edit(content=f"{label} — item #{item.id} is now **{item.state}**", view=self)
        await interaction.followup.send(f"Done: item #{item.id} → {item.state}", ephemeral=True)
        await self.bot.announce(
            f"Owner decision on item #{item.id} ({item.title}): **{item.state}** by {interaction.user.mention}"
        )

    def _disable(self) -> None:
        for child in self.children:
            child.disabled = True

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success, custom_id="owner:approve")
    async def approve_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, True)

    @discord.ui.button(label="Send back", style=discord.ButtonStyle.danger, custom_id="owner:revise")
    async def revise_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, False)


class ApprovalBot(discord.Client):
    def __init__(self, config: Config, db: WorkflowDB):
        super().__init__(intents=discord.Intents.default())
        self.config = config
        self.db = db
        self.tree = app_commands.CommandTree(self)
        self._reminder_job = None

    async def setup_hook(self) -> None:
        for command in (assign, submit, review, queue, deliver, status):
            self.tree.add_command(command)
        await self.tree.sync()
        self._start_reminders()

    async def on_ready(self) -> None:
        log.info("logged in as %s (%s)", self.user, getattr(self.user, "id", "?"))

    async def announce(self, text: str) -> None:
        if self.config.log_channel_id is None:
            return
        channel = self.get_channel(self.config.log_channel_id)
        if channel is None:
            log.warning("log channel %s not found", self.config.log_channel_id)
            return
        try:
            await channel.send(text)
        except discord.HTTPException as exc:
            log.warning("announce failed: %s", exc)

    def _start_reminders(self) -> None:
        interval = max(1, self.config.reminder_interval_minutes)
        bot = self

        @tasks.loop(minutes=interval)
        async def reminder_job() -> None:
            for item in bot.db.due_reminders():
                bot.db.mark_reminder_sent(item.id)
                await bot.announce(
                    f"⏰ Reminder: item #{item.id} ({item.title}) is due — state **{item.state}**, "
                    f"assignee <@{item.assignee_id}>"
                )

        self._reminder_job = reminder_job
        reminder_job.start()


@app_commands.command(name="assign", description="Create an item and assign it to a clip finder")
@app_commands.describe(title="Video title", member="Clip finder", due_hours="Hours until due")
async def assign(interaction: discord.Interaction, title: str, member: discord.Member, due_hours: int = 48):
    bot: ApprovalBot = interaction.client  # type: ignore[assignment]
    await interaction.response.defer(ephemeral=True)
    role = role_of(interaction.user, bot.config)
    try:
        item, created = bot.db.create_item(
            title=title,
            assignee_id=str(member.id),
            actor=str(interaction.user),
            actor_role=role,
            due_at=utcnow() + timedelta(hours=due_hours),
            action_key=f"interaction:{interaction.id}",
        )
    except WorkflowError as exc:
        await interaction.followup.send(error_text(exc), ephemeral=True)
        return
    if not created:
        await interaction.followup.send(f"Duplicate click ignored — item #{item.id} already exists.", ephemeral=True)
        return
    await interaction.followup.send(f"Item #{item.id} created and assigned to {member.mention}.", ephemeral=True)
    await bot.announce(f"📋 Item #{item.id} **{item.title}** assigned to {member.mention} — state **{item.state}**")


@app_commands.command(name="submit", description="Submit an item for manager review")
@app_commands.describe(item_id="Item number", note="Optional note")
async def submit(interaction: discord.Interaction, item_id: int, note: str = ""):
    bot: ApprovalBot = interaction.client  # type: ignore[assignment]
    await interaction.response.defer(ephemeral=True)
    try:
        current = bot.db.get_item(item_id)
        role = role_of(interaction.user, bot.config, current)
        item, applied = bot.db.submit(
            item_id, str(interaction.user), role, note or None, action_key=f"interaction:{interaction.id}"
        )
    except WorkflowError as exc:
        await interaction.followup.send(error_text(exc), ephemeral=True)
        return
    if not applied:
        await interaction.followup.send("Duplicate click ignored — already submitted.", ephemeral=True)
        return
    await interaction.followup.send(f"Item #{item.id} submitted → **{item.state}**", ephemeral=True)
    await bot.announce(f"📤 Item #{item.id} submitted by {interaction.user.mention} — awaiting manager review")


@app_commands.command(name="review", description="Manager review: approve to owner or request changes")
@app_commands.describe(item_id="Item number", approve="True to approve to owner, False to request changes", note="Feedback")
async def review(interaction: discord.Interaction, item_id: int, approve: bool, note: str = ""):
    bot: ApprovalBot = interaction.client  # type: ignore[assignment]
    await interaction.response.defer(ephemeral=True)
    role = role_of(interaction.user, bot.config)
    try:
        item, applied = bot.db.manager_review(
            item_id, str(interaction.user), role, approved=approve, note=note or None,
            action_key=f"interaction:{interaction.id}",
        )
    except WorkflowError as exc:
        await interaction.followup.send(error_text(exc), ephemeral=True)
        return
    if not applied:
        await interaction.followup.send("Duplicate click ignored — review already recorded.", ephemeral=True)
        return
    await interaction.followup.send(f"Item #{item.id} → **{item.state}**", ephemeral=True)
    if approve:
        view = ApprovalView(bot, item)
        await bot.announce(f"🟢 Item #{item.id} **{item.title}** is manager-approved — owner decision requested")
        await _post_owner_request(bot, item, view)
    else:
        await bot.announce(f"↩️ Changes requested on item #{item.id}: {note or 'see review'}")


async def _post_owner_request(bot: ApprovalBot, item: Item, view: ApprovalView) -> None:
    if bot.config.log_channel_id is None:
        return
    channel = bot.get_channel(bot.config.log_channel_id)
    if channel is None:
        return
    await channel.send(
        f"👤 **Owner approval needed** — item #{item.id}: **{item.title}**\n"
        f"Manager approved at version {item.version}. This handoff is valid for "
        f"{bot.config.token_ttl_hours}h.",
        view=view,
    )


@app_commands.command(name="queue", description="Show active items")
async def queue(interaction: discord.Interaction):
    bot: ApprovalBot = interaction.client  # type: ignore[assignment]
    items = [i for i in bot.db.list_items() if i.state in ACTIVE_STATES]
    if not items:
        await interaction.response.send_message("Queue is empty.", ephemeral=True)
        return
    lines = [f"#{i.id} [{i.state}] {i.title} — <@{i.assignee_id}> (v{i.version})" for i in items[:25]]
    await interaction.response.send_message("**Active queue**\n" + "\n".join(lines), ephemeral=True)


@app_commands.command(name="deliver", description="Mark an owner-approved item as delivered")
@app_commands.describe(item_id="Item number", note="Optional delivery note")
async def deliver(interaction: discord.Interaction, item_id: int, note: str = ""):
    bot: ApprovalBot = interaction.client  # type: ignore[assignment]
    await interaction.response.defer(ephemeral=True)
    role = role_of(interaction.user, bot.config)
    try:
        item, applied = bot.db.deliver(
            item_id, str(interaction.user), role, note or None, action_key=f"interaction:{interaction.id}"
        )
    except WorkflowError as exc:
        await interaction.followup.send(error_text(exc), ephemeral=True)
        return
    if not applied:
        await interaction.followup.send("Duplicate click ignored — already delivered.", ephemeral=True)
        return
    await interaction.followup.send(f"Item #{item.id} delivered ✅", ephemeral=True)
    await bot.announce(f"✅ Item #{item.id} delivered by {interaction.user.mention}")


@app_commands.command(name="status", description="Show one item and its audit trail")
@app_commands.describe(item_id="Item number")
async def status(interaction: discord.Interaction, item_id: int):
    bot: ApprovalBot = interaction.client  # type: ignore[assignment]
    try:
        item = bot.db.get_item(item_id)
    except WorkflowError as exc:
        await interaction.response.send_message(error_text(exc), ephemeral=True)
        return
    trail = bot.db.history(item_id)[-8:]
    lines = [f"**Item #{item.id}** — {item.title}", f"State: **{item.state}** (v{item.version})",
             f"Assignee: <@{item.assignee_id}>  Due: {item.due_at or '—'}"]
    for ev in trail:
        lines.append(f"- {ev['created_at']} {ev['actor']} [{ev['actor_role']}] {ev['action']} "
                     f"{ev['from_state'] or '∅'}→{ev['to_state']}")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = Config.from_env()
    db = WorkflowDB(config.db_path, token_ttl_hours=config.token_ttl_hours)
    bot = ApprovalBot(config, db)
    try:
        bot.run(config.token)
    finally:
        db.close()


if __name__ == "__main__":
    main()

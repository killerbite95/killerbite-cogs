"""Discord views for inhouse setup, queues, ready checks and matches."""

import discord
from redbot.core.i18n import Translator

_ = Translator("Inhouses", __file__)
LANES = ("top", "jungle", "mid", "adc", "support")


class SetupModal(discord.ui.Modal):
    def __init__(self, cog, guild_id, channel_id, owner_id):
        super().__init__(title=_("Create an inhouse queue"), timeout=300)
        self.cog, self.guild_id, self.channel_id, self.owner_id = cog, guild_id, channel_id, owner_id
        self.name_input = discord.ui.TextInput(label=_("Queue name"), max_length=80)
        self.timeout_input = discord.ui.TextInput(label=_("Ready check seconds (30–1800)"), default="120", max_length=4)
        self.test_input = discord.ui.TextInput(label=_("Test mode: yes or no"), default="no", max_length=3)
        for item in (self.name_input, self.timeout_input, self.test_input):
            self.add_item(item)

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message(_("This setup belongs to another user."), ephemeral=True)
            return
        try:
            seconds = int(self.timeout_input.value)
            test = self.test_input.value.casefold().strip()
            if not 30 <= seconds <= 1800 or test not in ("yes", "no", "sí", "si"):
                raise ValueError
        except ValueError:
            await interaction.response.send_message(_("Check the ready timeout and test mode."), ephemeral=True)
            return
        view = SetupConfirmView(self.cog, self.guild_id, self.channel_id, self.owner_id, self.name_input.value, seconds, test in ("yes", "sí", "si"))
        await interaction.response.send_message(_("Queue: {name} · ready: {seconds}s · test: {test}").format(name=self.name_input.value, seconds=seconds, test=test), view=view, ephemeral=True)


class SetupConfirmView(discord.ui.View):
    def __init__(self, cog, guild_id, channel_id, owner_id, name, seconds, test_mode):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.channel_id, self.owner_id = cog, guild_id, channel_id, owner_id
        self.name, self.seconds, self.test_mode = name, seconds, test_mode
        self.confirm.label = _("Create queue")

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id and interaction.guild_id == self.guild_id:
            return True
        await interaction.response.send_message(_("This setup belongs to another user."), ephemeral=True)
        return False

    @discord.ui.button(label="Create queue", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_setup_confirm(interaction, self.channel_id, self.name, self.seconds, self.test_mode)
        self.stop()


class SetupView(discord.ui.View):
    def __init__(self, cog, guild_id, channel_id, owner_id):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.channel_id, self.owner_id = cog, guild_id, channel_id, owner_id
        self.configure.label = _("Configure queue")

    @discord.ui.button(label="Configure queue", style=discord.ButtonStyle.primary)
    async def configure(self, interaction, button):
        if interaction.user.id != self.owner_id or interaction.guild_id != self.guild_id:
            await interaction.response.send_message(_("This setup belongs to another user."), ephemeral=True)
            return
        await interaction.response.send_modal(SetupModal(self.cog, self.guild_id, self.channel_id, self.owner_id))


class PositionSelect(discord.ui.Select):
    def __init__(self, cog, secondary=False):
        self.secondary = secondary
        options = [discord.SelectOption(label=lane.upper(), value=lane, emoji=cog.position_icon(lane)) for lane in LANES]
        options.append(discord.SelectOption(label=_("No secondary") if secondary else _("Fill"), value="none" if secondary else "fill", emoji=None if secondary else cog.position_icon("fill")))
        super().__init__(placeholder=_("Secondary position") if secondary else _("Primary position"), options=options, row=1 if secondary else 0)

    async def callback(self, interaction):
        if self.secondary:
            self.view.secondary = None if self.values[0] == "none" else self.values[0]
        else:
            self.view.primary = self.values[0]
        await interaction.response.defer()


class PreferenceView(discord.ui.View):
    def __init__(self, cog, queue_id, user_id):
        super().__init__(timeout=180)
        self.cog, self.queue_id, self.user_id = cog, queue_id, user_id
        self.primary = self.secondary = None
        self.allow_fill = False
        self.add_item(PositionSelect(cog))
        self.add_item(PositionSelect(cog, secondary=True))
        self.fill.label = _("Allow Fill: off")
        self.submit.label = _("Join queue")

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(_("This selection belongs to another player."), ephemeral=True)
        return False

    @discord.ui.button(label="Allow Fill: off", style=discord.ButtonStyle.secondary, row=2)
    async def fill(self, interaction, button):
        self.allow_fill = not self.allow_fill
        button.label = _("Allow Fill: on") if self.allow_fill else _("Allow Fill: off")
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Join queue", style=discord.ButtonStyle.success, row=2)
    async def submit(self, interaction, button):
        if not self.primary:
            await interaction.response.send_message(_("Choose a primary position."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_join_interaction(interaction, self.queue_id, None if self.primary == "fill" else self.primary, self.secondary, self.allow_fill or self.primary == "fill")
        self.stop()


class DuoSelect(discord.ui.UserSelect):
    def __init__(self, cog, queue_id):
        super().__init__(placeholder=_("Choose your duo"), min_values=1, max_values=1)
        self.cog, self.queue_id = cog, queue_id

    async def callback(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_invite_interaction(interaction, self.queue_id, self.values[0])


class DuoSelectView(discord.ui.View):
    def __init__(self, cog, queue_id, user_id):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.add_item(DuoSelect(cog, queue_id))

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(_("This selection belongs to another player."), ephemeral=True)
        return False


class QueueView(discord.ui.View):
    def __init__(self, cog, enabled=True):
        super().__init__(timeout=None)
        self.cog = cog
        self.join.label = _("Join / change positions")
        self.leave.label = _("Leave queue")
        self.duo.label = _("Invite duo")
        self.disband.label = _("Leave duo")
        self.join.disabled = not enabled
        self.duo.disabled = not enabled

    @discord.ui.button(label="Join / change positions", style=discord.ButtonStyle.success, custom_id="inhouse:join")
    async def join(self, interaction, button):
        await self.cog.inhouse_preferences(interaction)

    @discord.ui.button(label="Leave queue", style=discord.ButtonStyle.secondary, custom_id="inhouse:leave")
    async def leave(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_leave_interaction(interaction)

    @discord.ui.button(label="Invite duo", style=discord.ButtonStyle.primary, custom_id="inhouse:duo")
    async def duo(self, interaction, button):
        await self.cog.inhouse_duo_panel(interaction)

    @discord.ui.button(label="Leave duo", style=discord.ButtonStyle.secondary, custom_id="inhouse:duo_disband")
    async def disband(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_disband_interaction(interaction)


class DuoInviteView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.accept.label = _("Accept duo")
        self.decline.label = _("Decline duo")

    @discord.ui.button(label="Accept duo", style=discord.ButtonStyle.success, custom_id="inhouse:duo_accept")
    async def accept(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_duo_response(interaction, True)

    @discord.ui.button(label="Decline duo", style=discord.ButtonStyle.secondary, custom_id="inhouse:duo_decline")
    async def decline(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_duo_response(interaction, False)


class ReadyView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.ready.label = _("Ready")
        self.decline.label = _("Decline")

    @discord.ui.button(label="Ready", style=discord.ButtonStyle.success, custom_id="inhouse:ready")
    async def ready(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_ready_interaction(interaction, True)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger, custom_id="inhouse:reject")
    async def decline(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_ready_interaction(interaction, False)


class RankingView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.previous.label = _("Previous")
        self.next.label = _("Next")

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, custom_id="inhouse:ranking_previous")
    async def previous(self, interaction, button):
        await interaction.response.defer()
        await self.cog.inhouse_board_page(interaction, -1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, custom_id="inhouse:ranking_next")
    async def next(self, interaction, button):
        await interaction.response.defer()
        await self.cog.inhouse_board_page(interaction, 1)


class InhouseLobbyView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.winner_a.label = _("Side A wins")
        self.winner_b.label = _("Side B wins")
        self.confirm.label = _("Confirm result")
        self.dispute.label = _("Dispute result")

    @discord.ui.button(label="Side A wins", style=discord.ButtonStyle.primary, custom_id="inhouse:result_a", row=0)
    async def winner_a(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_result_interaction(interaction, "a")

    @discord.ui.button(label="Side B wins", style=discord.ButtonStyle.primary, custom_id="inhouse:result_b", row=0)
    async def winner_b(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_result_interaction(interaction, "b")

    @discord.ui.button(label="Confirm result", style=discord.ButtonStyle.success, custom_id="inhouse:result_confirm", row=1)
    async def confirm(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_result_decision(interaction, True)

    @discord.ui.button(label="Dispute result", style=discord.ButtonStyle.danger, custom_id="inhouse:result_dispute", row=1)
    async def dispute(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.inhouse_result_decision(interaction, False)

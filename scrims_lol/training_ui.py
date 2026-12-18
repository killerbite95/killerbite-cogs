"""Discord controls for independent scrim publications and encounters."""

import discord
from redbot.core.i18n import Translator

_ = Translator("ScrimsLoL", __file__)


class PostSlotSelect(discord.ui.Select):
    def __init__(self, cog, message_id):
        self.cog, self.message_id = cog, message_id
        options = [discord.SelectOption(label=f"{side.upper()} · {lane.title()}", value=f"{side}:{lane}", emoji=cog.position_icon(lane))
                   for side in ("a", "b") for lane in ("top", "jungle", "mid", "adc", "support")]
        super().__init__(placeholder=_("Choose your side and position"), options=options)

    async def callback(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        side, lane = self.values[0].split(":", 1)
        await self.cog.training_signup_interaction(interaction, self.message_id, side, lane)


class PostSlotView(discord.ui.View):
    def __init__(self, cog, message_id, user_id):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.add_item(PostSlotSelect(cog, message_id))

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(_("This selection belongs to another player."), ephemeral=True)
        return False


class TrainingPostView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.accept.label = _("Accept Scrim")
        self.join.label = _("Join")
        self.leave.label = _("Leave")

    @discord.ui.button(label="Join", style=discord.ButtonStyle.primary, custom_id="training:join")
    async def join(self, interaction, button):
        await interaction.response.send_message(_("Choose your side and position"), view=PostSlotView(self.cog, interaction.message.id, interaction.user.id), ephemeral=True)

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.secondary, custom_id="training:leave")
    async def leave(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_leave_interaction(interaction)

    @discord.ui.button(label="Accept Scrim", style=discord.ButtonStyle.success, custom_id="training:accept")
    async def accept(self, interaction, button):
        if interaction.guild is None:
            await interaction.response.send_message(_("This only works in a server."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_accept_interaction(interaction)


class ResultModal(discord.ui.Modal):
    def __init__(self, cog, game_id):
        super().__init__(title=_("Record Scrim result"))
        self.cog, self.game_id = cog, game_id
        self.winner = discord.ui.TextInput(label=_("Winning side (A or B)"), max_length=1)
        self.add_item(self.winner)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_result_interaction(interaction, self.game_id, self.winner.value)


class ResultChoice(discord.ui.View):
    def __init__(self, cog, game_id, user_id):
        super().__init__(timeout=180)
        self.cog, self.game_id, self.user_id = cog, game_id, user_id
        self.side_a.label = _("Side A wins")
        self.side_b.label = _("Side B wins")

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(_("This selection belongs to another player."), ephemeral=True)
        return False

    async def choose(self, interaction, side):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_result_interaction(interaction, self.game_id, side)
        self.stop()

    @discord.ui.button(label="Side A wins", style=discord.ButtonStyle.primary)
    async def side_a(self, interaction, button):
        await self.choose(interaction, "a")

    @discord.ui.button(label="Side B wins", style=discord.ButtonStyle.primary)
    async def side_b(self, interaction, button):
        await self.choose(interaction, "b")


class ResultDecisionView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.confirm.label = _("Confirm result")
        self.dispute.label = _("Dispute result")

    @discord.ui.button(label="Confirm result", style=discord.ButtonStyle.success, custom_id="match:confirm")
    async def confirm(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_decision(interaction, True)

    @discord.ui.button(label="Dispute result", style=discord.ButtonStyle.danger, custom_id="match:dispute")
    async def dispute(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_decision(interaction, False)


class LaneSelect(discord.ui.Select):
    def __init__(self, cog):
        super().__init__(placeholder=_("Choose a position"), options=[discord.SelectOption(label=_(lane.title()), value=lane, emoji=cog.position_icon(lane)) for lane in ("top", "jungle", "mid", "adc", "support")], row=0)

    async def callback(self, interaction):
        self.view.lane = self.values[0]
        await interaction.response.defer()


class PlayerSelect(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(placeholder=_("Choose a player"), min_values=1, max_values=1, row=1)

    async def callback(self, interaction):
        self.view.player = self.values[0]
        await interaction.response.defer()


class LineupView(discord.ui.View):
    def __init__(self, cog, user_id, game_id=None):
        super().__init__(timeout=180)
        self.cog, self.user_id, self.lane, self.player = cog, user_id, None, None
        self.game_id = game_id
        self.add_item(LaneSelect(cog))
        self.add_item(PlayerSelect())
        self.save.label = _("Save player")

    async def interaction_check(self, interaction):
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(_("This selection belongs to another player."), ephemeral=True)
        return False

    @discord.ui.button(label="Save player", style=discord.ButtonStyle.primary, row=2)
    async def save(self, interaction, button):
        if not self.lane or not self.player:
            await interaction.response.send_message(_("Choose a position and a player."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_slot_interaction(interaction, self.lane, self.player, self.game_id)
        self.stop()


class EncounterView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.start.label = _("Start game")
        self.lineup.label = _("Edit lineup")
        self.result.label = _("Record result")
        self.again.label = _("Play another")
        self.accept.label = _("Accept another")
        self.decline.label = _("Decline")
        self.finish.label = _("Finish encounter")

    @discord.ui.button(label="Start game", style=discord.ButtonStyle.primary, custom_id="training:start", row=0)
    async def start(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_button(interaction, "start")

    @discord.ui.button(label="Edit lineup", style=discord.ButtonStyle.secondary, custom_id="training:lineup", row=0)
    async def lineup(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_lineup_panel(interaction)

    @discord.ui.button(label="Record result", style=discord.ButtonStyle.primary, custom_id="training:result", row=0)
    async def result(self, interaction, button):
        await self.cog.training_result_modal(interaction)

    @discord.ui.button(label="Play another", style=discord.ButtonStyle.success, custom_id="training:again", row=1)
    async def again(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_button(interaction, "propose")

    @discord.ui.button(label="Accept another", style=discord.ButtonStyle.success, custom_id="training:agree", row=1)
    async def accept(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_button(interaction, "accept")

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.secondary, custom_id="training:decline", row=1)
    async def decline(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_button(interaction, "decline")

    @discord.ui.button(label="Finish encounter", style=discord.ButtonStyle.danger, custom_id="training:finish", row=1)
    async def finish(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.training_button(interaction, "finish")

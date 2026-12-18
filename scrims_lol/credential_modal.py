"""Owner-only write-only configuration of Red shared API credentials."""

import discord
from redbot.core.i18n import Translator

_ = Translator("ScrimsLoL", __file__)
SERVICES = {"nan": "nan", "arencup": "arencup_draft"}


class CredentialModal(discord.ui.Modal):
    def __init__(self, bot, owner_id, service):
        super().__init__(title=_("Configure integration token"), timeout=180)
        self.bot, self.owner_id, self.service = bot, owner_id, service
        self.token_input = discord.ui.TextInput(label=_("API token"), min_length=1, max_length=512, required=True)
        self.add_item(self.token_input)

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner_id or not await self.bot.is_owner(interaction.user):
            await interaction.response.send_message(_("Only the bot owner can configure credentials."), ephemeral=True)
            return
        token = str(self.token_input.value).strip()
        if not token:
            await interaction.response.send_message(_("The token cannot be empty."), ephemeral=True)
            return
        try:
            await self.bot.set_shared_api_tokens(SERVICES[self.service], api_key=token)
        except Exception:
            await interaction.response.send_message(_("Could not save credentials."), ephemeral=True)
            return
        finally:
            token = None
        await interaction.response.send_message(_("Credentials saved. Integrations remain unchanged."), ephemeral=True)

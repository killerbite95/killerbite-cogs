"""Private Discord controls for player-declared identities."""

import asyncio
import logging
import sqlite3

import discord
from redbot.core.i18n import Translator

_ = Translator("Inhouses", __file__)

log = logging.getLogger("red.killerbite-cogs.inhouses_lol.identity")
PAGE_SIZE = 4


def profile_embed(profile, page=0):
    embed = discord.Embed(title=_("Player identity"), colour=discord.Colour.blurple())
    accounts = profile["accounts"]
    start = page * PAGE_SIZE
    lines = [f"{account_id}: {discord.utils.escape_markdown(name)}" + (" ★" if primary else "")
             for account_id, name, primary in accounts[start:start + PAGE_SIZE]]
    embed.add_field(name=_("Accounts"), value="\n".join(lines) or "—", inline=False)
    aliases = discord.utils.escape_markdown(", ".join(profile["aliases"]))
    embed.add_field(name=_("Aliases"), value=(aliases[:1020] + "…" if len(aliases) > 1024 else aliases) or "—", inline=False)
    history = [f"{account_id}: {discord.utils.escape_markdown(name)}" for account_id, name in profile["history"]]
    embed.add_field(name=_("Name history (most recent)"), value="\n".join(history[-8:])[-1024:] or "—", inline=False)
    embed.set_footer(text=_("Accounts page {page} · Names are player-declared, not verified").format(page=page + 1))
    return embed


class AccountSelect(discord.ui.Select):
    def __init__(self, view, accounts):
        options = [discord.SelectOption(label=name[:100], value=str(account_id),
                                       description=_("Primary") if primary else _("Alternative"),
                                       default=account_id == view.selected_id)
                   for account_id, name, primary in accounts]
        super().__init__(placeholder=_("Select an account"), options=options, row=0)
        self.owner_view = view

    async def callback(self, interaction):
        self.owner_view.selected_id = int(self.values[0])
        for option in self.options:
            option.default = option.value == self.values[0]
        await interaction.response.edit_message(view=self.owner_view)


class NameModal(discord.ui.Modal):
    def __init__(self, panel, action):
        titles = {"add": _("Add account"), "rename": _("Change Riot ID"), "alias": _("Add alias"), "unalias": _("Remove alias")}
        super().__init__(title=titles[action], timeout=300)
        self.panel = panel
        self.action = action
        self.account_id = panel.selected_id
        self.name_input = discord.ui.TextInput(label=_("Riot ID") if action in ("add", "rename") else _("Alias"),
                                               placeholder="Name#Tag" if action in ("add", "rename") else None,
                                               max_length=100)
        self.add_item(self.name_input)

    async def on_submit(self, interaction):
        if not self.panel.is_active() or self.panel.invalidated:
            await interaction.response.send_message(_("This panel is no longer available. Open a new one."), ephemeral=True)
            return
        if not self.panel.is_owner(interaction):
            await interaction.response.send_message(_("This panel belongs to another player."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        store = self.panel.store
        gid, uid, name = self.panel.guild_id, self.panel.user_id, self.name_input.value
        operations = {
            "add": (store.add_account, (gid, uid, name)),
            "rename": (store.rename_account, (gid, uid, self.account_id, name)),
            "alias": (store.add_alias, (gid, uid, name)),
            "unalias": (store.remove_alias, (gid, uid, name)),
        }
        await self.panel.perform(interaction, *operations[self.action])


class HistoryPanel(discord.ui.View):
    def __init__(self, parent, page=0):
        super().__init__(timeout=300)
        self.parent, self.page = parent, page
        self.previous.label = _("Previous")
        self.next.label = _("Next")
        self.accounts.label = _("Accounts")
        parent.views.add(self)
        self.previous.disabled = page == 0
        self.next.disabled = (page + 1) * 8 >= len(parent.profile["history"])

    async def interaction_check(self, interaction):
        return await self.parent.interaction_check(interaction)

    def embed(self):
        history = self.parent.profile["history"]
        lines = [f"{account_id}: {discord.utils.escape_markdown(name)}" for account_id, name in history[self.page * 8:(self.page + 1) * 8]]
        return discord.Embed(title=_("Account name history · {page}").format(page=self.page + 1), description="\n".join(lines) or "—", colour=discord.Colour.blurple())

    async def change(self, interaction, page):
        view = HistoryPanel(self.parent, page)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        await self.change(interaction, self.page - 1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next(self, interaction, button):
        await self.change(interaction, self.page + 1)

    @discord.ui.button(label="Accounts", style=discord.ButtonStyle.primary)
    async def accounts(self, interaction, button):
        await interaction.response.edit_message(embed=profile_embed(self.parent.profile, self.parent.page), view=self.parent)


class IdentityPanel(discord.ui.View):
    def __init__(self, store, guild_id, user_id, profile, page=0, views=None, is_active=None, call=None):
        super().__init__(timeout=300)
        self.views = views if views is not None else set()
        self.views.add(self)
        self.is_active = is_active if is_active is not None else lambda: True
        self.invalidated = False
        self.call = call if call is not None else asyncio.to_thread
        self.store, self.guild_id, self.user_id = store, guild_id, user_id
        for item, label in ((self.add, _("Add account")), (self.rename, _("Change Riot ID")),
                            (self.primary, _("Set primary")), (self.retire, _("Retire account")),
                            (self.add_alias, _("Add alias")), (self.remove_alias, _("Remove alias")),
                            (self.show_history, _("Full history")), (self.previous, _("Previous")),
                            (self.next, _("Next"))):
            item.label = label
        self.profile, self.page, self.selected_id = profile, page, None
        accounts = profile["accounts"][page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        if accounts:
            self.add_item(AccountSelect(self, accounts))
        self.previous.disabled = page == 0
        self.next.disabled = (page + 1) * PAGE_SIZE >= len(profile["accounts"])

    def is_owner(self, interaction):
        return interaction.guild_id == self.guild_id and interaction.user.id == self.user_id

    async def interaction_check(self, interaction):
        if self.is_owner(interaction) and self.is_active() and not self.invalidated:
            return True
        await interaction.response.send_message(_("This panel belongs to another player."), ephemeral=True)
        return False

    async def perform(self, interaction, operation, args):
        try:
            def guarded():
                if self.invalidated or not self.is_active():
                    raise ValueError("This panel is no longer available. Open a new one.")
                return operation(*args)
            await self.call(guarded)
            profile = await self.call(self.store.list_profile, self.guild_id, self.user_id)
        except sqlite3.IntegrityError:
            await interaction.followup.send(_("That Riot ID or alias is already registered. Contact staff if needed."), ephemeral=True)
            return
        except ValueError as exc:
            await interaction.followup.send(_(str(exc)), ephemeral=True)
            return
        except sqlite3.Error:
            log.exception("Identity storage operation failed")
            await interaction.followup.send(_("Could not update your identity. Please try again or contact staff."), ephemeral=True)
            return
        if self.invalidated or not self.is_active():
            await interaction.followup.send(_("This panel is no longer available. Open a new one."), ephemeral=True)
            return
        page = min(self.page, max(0, (len(profile["accounts"]) - 1) // PAGE_SIZE))
        for view in list(self.views):
            owner = getattr(view, "parent", view)
            if getattr(owner, "guild_id", None) == self.guild_id and getattr(owner, "user_id", None) == self.user_id:
                owner.invalidated = True
                view.stop()
        new_view = IdentityPanel(self.store, self.guild_id, self.user_id, profile, page, self.views, self.is_active, self.call)
        message = getattr(interaction, "message", None)
        if message is not None:
            try:
                await message.edit(embed=profile_embed(profile, page), view=new_view)
                await interaction.followup.send(_("Identity updated."), ephemeral=True)
                return
            except discord.HTTPException:
                log.warning("Could not update identity panel message")
        await interaction.followup.send(_("Identity updated."), embed=profile_embed(profile, page), view=new_view, ephemeral=True)

    async def require_selection(self, interaction):
        if self.selected_id is not None:
            return True
        await interaction.response.send_message(_("Select an account first."), ephemeral=True)
        return False

    @discord.ui.button(label="Add account", style=discord.ButtonStyle.success, row=1)
    async def add(self, interaction, button):
        await interaction.response.send_modal(NameModal(self, "add"))

    @discord.ui.button(label="Change Riot ID", style=discord.ButtonStyle.secondary, row=1)
    async def rename(self, interaction, button):
        if await self.require_selection(interaction):
            await interaction.response.send_modal(NameModal(self, "rename"))

    @discord.ui.button(label="Set primary", style=discord.ButtonStyle.primary, row=1)
    async def primary(self, interaction, button):
        if await self.require_selection(interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.perform(interaction, self.store.set_primary, (self.guild_id, self.user_id, self.selected_id))

    @discord.ui.button(label="Retire account", style=discord.ButtonStyle.danger, row=1)
    async def retire(self, interaction, button):
        if await self.require_selection(interaction):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.perform(interaction, self.store.retire_account, (self.guild_id, self.user_id, self.selected_id))

    @discord.ui.button(label="Add alias", style=discord.ButtonStyle.secondary, row=2)
    async def add_alias(self, interaction, button):
        await interaction.response.send_modal(NameModal(self, "alias"))

    @discord.ui.button(label="Remove alias", style=discord.ButtonStyle.secondary, row=2)
    async def remove_alias(self, interaction, button):
        await interaction.response.send_modal(NameModal(self, "unalias"))

    @discord.ui.button(label="Full history", style=discord.ButtonStyle.secondary, row=2)
    async def show_history(self, interaction, button):
        view = HistoryPanel(self)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    async def turn_page(self, interaction, page):
        await interaction.response.defer()
        try:
            profile = await self.call(self.store.list_profile, self.guild_id, self.user_id)
        except sqlite3.Error:
            log.exception("Identity profile read failed")
            await interaction.followup.send(_("Could not load your profile. Please try again."), ephemeral=True)
            return
        page = min(max(page, 0), max(0, (len(profile["accounts"]) - 1) // PAGE_SIZE))
        await interaction.edit_original_response(embed=profile_embed(profile, page),
                                                 view=IdentityPanel(self.store, self.guild_id, self.user_id, profile, page, self.views, self.is_active, self.call))

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, row=3)
    async def previous(self, interaction, button):
        await self.turn_page(interaction, self.page - 1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary, row=3)
    async def next(self, interaction, button):
        await self.turn_page(interaction, self.page + 1)

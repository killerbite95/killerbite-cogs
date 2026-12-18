"""Resolve application-owned position emojis without storing Discord IDs."""

NAMES = {"top": "Top_icon", "jungle": "Jungle_icon", "mid": "Middle_icon", "adc": "Bottom_icon", "support": "Support_icon", "fill": "Specialist_icon"}
FALLBACKS = {"top": "🗡️", "jungle": "🌲", "mid": "🔮", "adc": "🏹", "support": "🛡️", "fill": "🔄"}


class PositionIcons:
    def __init__(self):
        self._icons = {}

    async def refresh(self, bot):
        fetch = getattr(bot, "fetch_application_emojis", None)
        if not callable(fetch):
            self._icons = {}
            return False
        try:
            emojis = await fetch()
            names = set(NAMES.values())
            self._icons = {emoji.name: emoji for emoji in emojis if getattr(emoji, "name", None) in names and getattr(emoji, "available", True)}
            return True
        except Exception:
            self._icons = {}
            return False

    def get(self, lane):
        return self._icons.get(NAMES.get(lane)) or FALLBACKS.get(lane, "🔄")

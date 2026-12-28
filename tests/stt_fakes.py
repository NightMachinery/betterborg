"""Shared fakes for the tests of the Transcribe bot's settings."""


class MemoryStore:
    """`stt_preferences.DatabaseStore` in a dictionary."""

    def __init__(self, saved=None):
        self.saved = {} if saved is None else saved

    def get(self, user_id):
        return dict(self.saved.get(user_id, {}))

    def update(self, user_id, change):
        data = self.get(user_id)
        change(data)
        self.saved[user_id] = data

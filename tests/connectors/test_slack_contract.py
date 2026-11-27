"""Slack, the reference notifier, against the notifier contract."""
from pathlib import Path

from dexraflow.notify.slack import SlackNotifier
from dexraflow.testing import NotifierContract


class TestSlack(NotifierContract):
    fixtures = Path(__file__).parent / "fixtures" / "slack"

    def make_notifier(self, http, configured):
        notifier = SlackNotifier(f"https://hooks.example.com/services/{self.CREDENTIAL}", post=http.post)
        if not configured:
            notifier.url = ""
        return notifier

import argparse
import threading
import unittest
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

from tests.support import Game, HttpCase, url
from wire import JsonHandler, exchange


class Relay(JsonHandler):
    def dispatch_json(self, method, path, data):
        mode = self.server.loss
        if mode == "before":
            self.close_connection = True
            return
        body = data if method == "POST" else None
        reply = exchange(self.server.target + self.path, body, timeout=6)
        if reply is None or mode == "after":
            self.close_connection = True
            return
        self.send_json(*reply)


class ReliefGame(Game):
    def start(self):
        super().start()
        self.gate_relay = self.add_relay(self.gates["A"])
        self.desk_relay = self.add_relay(self.desk)
        self.desk.gate_link.addresses["A"] = url(self.gate_relay)

    def add_relay(self, target):
        relay = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        relay.target = url(target)
        relay.loss = None
        self.servers.append(relay)
        thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.threads.append(thread)
        return relay

    @contextmanager
    def offline(self):
        station = self.gates["A"]
        desk = station.desk_url
        station.desk_url = None
        self.gate_relay.loss = "before"
        try:
            yield
        finally:
            station.desk_url = desk
            self.gate_relay.loss = None

    def lose_desk_reply(self, path, data):
        self.desk_relay.loss = "after"
        try:
            return exchange(url(self.desk_relay) + path, data, timeout=8)
        finally:
            self.desk_relay.loss = None


class LabCase(HttpCase):
    def setUp(self):
        self.game = self.enterContext(ReliefGame())


class Baseline(LabCase):
    def test_normal_round_trip(self):
        self.response(self.game.open())
        h_out = self.leave("H1", "h-out")
        permit = self.assign(h_out["vacancy"], "X", "A", "x-pass")
        x_in = self.response(self.game.admit("A", permit, "x-in"))["receipt"]
        with self.game.offline():
            self.response(self.game.leave(x_in["occurrence"], "x-out"), 503)
        x_out = self.response(self.game.leave(x_in["occurrence"], "x-out"))["receipt"]
        permit = self.assign(x_out["vacancy"], "H1", "A", "h-pass")
        h_in = self.response(self.game.admit("A", permit, "h-in"))["receipt"]
        book = self.response(self.game.book("shift"))
        self.assertEqual(book["actions"], [h_out, x_in, x_out, h_in])
        self.assertEqual(book["teams"]["home"]["substitutions"], 2)
        self.game.reopen()
        self.assertEqual(self.response(self.game.send("/book", book=book["book"])), book)


class Feature(LabCase):
    def install(self):
        self.response(self.game.open())
        h_out = self.leave("H1", "h-out")
        data = {"vacancy": h_out["vacancy"], "substitute": "X", "gate": "A", "request": "relief"}
        installed = self.response(self.game.send("/relief", data))
        self.assertEqual(installed["status"], "installed")
        self.relief = installed["relief"]
        return h_out

    def action(self, action, request):
        return self.game.send("/relief-action", {"relief": self.relief, "action": action, "request": request}, gate="A")

    def convert(self, request):
        return self.game.send("/relief-convert", {"relief": self.relief, "request": request})

    def test_offline_return_wins(self):
        h_out = self.install()
        self.response(self.convert("early"), 409)
        with self.game.offline():
            self.response(self.action("return", "early-return"), 409)
            x_in = self.response(self.action("enter", "x-in"))["receipt"]
            x_out = self.response(self.action("leave", "x-out"))["receipt"]
            self.game.controls["A"].drop("after", "/relief-action", times=1, request="h-in")
            self.assertIsNone(self.action("return", "h-in"))
            h_in = self.response(self.game.lookup("h-in", gate="A"))["receipt"]
            self.assertEqual(self.response(self.convert("convert"))["status"], "pending")
            self.response(self.game.assign(h_out["vacancy"], "Y", "B", "other-pass"), 409)
            self.assertEqual(self.response(self.game.book("shift"))["status"], "pending")
        self.game.reopen()
        self.response(self.game.lookup("convert"), 409)
        self.assertEqual(self.response(self.game.lookup("h-in", gate="A"))["receipt"], h_in)
        self.response(self.action("leave", "x-in"), 409)
        book = self.response(self.game.lookup("shift"))
        self.assertEqual(book["status"], "sealed")
        self.assertEqual(book["actions"], [h_out, x_in, x_out, h_in])
        self.assertEqual(book["teams"]["home"]["substitutions"], 0)
        self.assertIn("H1", self.players(book["teams"]["home"]))
        self.assertEqual(book["open_vacancies"], [])
        self.assertEqual(self.response(self.game.send("/book", book=book["book"])), book)

    def test_conversion_preserves_prior_exit(self):
        self.install()
        x_in = self.response(self.action("enter", "x-in"))["receipt"]
        self.assertIn("X", self.players(self.response(self.game.current())))
        with self.game.offline():
            x_out = self.response(self.action("leave", "x-out"))["receipt"]
            self.assertEqual(self.response(self.convert("convert"))["status"], "pending")
            self.response(self.game.leave(x_in["occurrence"], "ordinary-x-out", gate="B"), 409)
            other = self.leave("H2", "other-out", gate="B")
            permit = self.assign(other["vacancy"], "Y", "B", "y-pass")
            self.response(self.game.admit("B", permit, "y-in"))
            self.assertEqual(self.response(self.game.book("shift"))["status"], "pending")
        self.assertIsNone(self.game.lose_desk_reply("/relief-convert", {"relief": self.relief, "request": "convert"}))
        self.game.reopen()
        self.assertEqual(self.response(self.game.lookup("convert"))["status"], "converted")
        self.response(self.action("return", "h-in"), 409)
        self.response(self.game.leave(x_in["occurrence"], "later-x-out", gate="B"), 409)
        book = self.response(self.game.lookup("shift"))
        self.assertEqual(book["status"], "sealed")
        self.assertEqual([row for row in book["actions"] if row["player"] == "X"], [x_in, x_out])
        self.assertEqual(book["open_vacancies"], [x_out["vacancy"]])
        self.assertEqual(book["teams"]["home"]["substitutions"], 2)
        self.assign(x_out["vacancy"], "Z", "B", "z-pass")

    def test_conversion_while_present(self):
        self.install()
        x_in = self.response(self.action("enter", "x-in"))["receipt"]
        self.assertEqual(self.response(self.convert("convert"))["status"], "converted")
        self.response(self.action("leave", "late-x-out"), 409)
        self.response(self.action("return", "late-return"), 409)
        x_out = self.response(self.game.leave(x_in["occurrence"], "ordinary-x-out", gate="B"))["receipt"]
        self.assertEqual(x_out["occurrence"], x_in["occurrence"])
        self.response(self.game.leave(x_in["occurrence"], "duplicate-x-out", gate="A"), 409)
        book = self.response(self.game.book("shift"))
        self.assertEqual(book["status"], "sealed")
        self.assertEqual(book["open_vacancies"], [x_out["vacancy"]])
        self.assertEqual(book["teams"]["home"]["substitutions"], 1)


def main():
    parser = argparse.ArgumentParser(description="Run the M17 temporary substitution scenarios")
    parser.add_argument("--feature", action="store_true")
    options = parser.parse_args()
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Feature if options.feature else Baseline)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())

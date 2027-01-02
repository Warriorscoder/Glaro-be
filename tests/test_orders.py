"""Orders, payments and admin rules, with the database and Paddle replaced.

    python -m unittest discover -s tests -t .

The rules inside the database itself are in db/migrations/10.
"""

import asyncio
import hashlib
import hmac
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from uuid import uuid4

import httpx

import main
from config import Settings, get_settings
from dependencies import get_current_admin, get_current_user, get_supabase
from services import payment_service
from services.pricing import price_sheet

ME = {"id": str(uuid4()), "email": "me@buyer.example"}
OTHER = {"id": str(uuid4()), "email": "other@buyer.example"}
SECRET = "whsec_test"


class Query:
    def __init__(self, rows):
        self.rows, self.tests, self.change, self.span, self.sort = rows, [], None, None, None
        self.negate = False

    def _add(self, test):
        negate, self.negate = self.negate, False
        self.tests.append((lambda r: not test(r)) if negate else test)
        return self

    def select(self, *_a, **_k): return self
    def limit(self, n): self.span = (0, n); return self
    def eq(self, c, v): return self._add(lambda r: r.get(c) == v)
    def neq(self, c, v): return self._add(lambda r: r.get(c) != v)
    def in_(self, c, v): return self._add(lambda r: r.get(c) in v)
    def is_(self, c, _null): return self._add(lambda r: r.get(c) is None)
    def contains(self, c, v): return self._add(lambda r: r.get(c) is not None and set(v) <= set(r[c]))
    def overlaps(self, c, v): return self._add(lambda r: bool(set(v) & set(r.get(c) or [])))
    def update(self, change): self.change = change; return self
    def order(self, c, desc=False): self.sort = self.sort or (c, desc); return self
    def range(self, a, b): self.span = (a, b + 1); return self

    @property
    def not_(self): self.negate = True; return self

    def execute(self):
        rows = [r for r in self.rows if all(t(r) for t in self.tests)]
        if self.change:
            for r in rows:
                r.update(self.change)
        if self.sort:
            rows = sorted(rows, key=lambda r: r.get(self.sort[0]) or "", reverse=self.sort[1])
        # Supabase never returns more than 1,000 rows at once.
        a, b = self.span or (0, 1000)
        return mock.Mock(data=[dict(r) for r in rows[a:min(b, a + 1000)]], count=len(rows))


class DB:
    def __init__(self):
        self.tables = {"stores": [], "orders": [], "order_rows": [], "signals": [
            {"slug": "no_reviews", "name": "No reviews app", "is_active": True},
            {"slug": "no_live_chat", "name": "No live chat", "is_active": True},
            {"slug": "no_blog_content", "name": "No blog", "is_active": False}]}
        self.refuse, self.views = None, 0
        self.tables["scheduled_runs"] = []

    def table(self, name): return Query(self.tables[name])

    def rpc(self, name, args):
        return mock.Mock(execute=lambda: mock.Mock(data=getattr(self, name)(**args)))

    def create_order(self, p_user, p_email, p_filters, p_price, p_rows):
        now = datetime.now(timezone.utc)
        order = {"id": str(uuid4()), "user_id": p_user, "login_email": p_email, "filters": p_filters,
                 "price_usd": p_price, "store_count": len(p_rows), "status": "pending",
                 "paddle_transaction_id": None, "created_at": now.isoformat(),
                 "expires_at": (now + timedelta(days=7)).isoformat()}
        self.tables["orders"].append(order)
        self.tables["order_rows"] += [{"order_id": order["id"], "position": n, "store": json.loads(json.dumps(r))}
                                      for n, r in enumerate(p_rows, 1)]
        return dict(order)

    def record_order_payment(self, p_transaction, p_amount, p_email):
        for o in self.tables["orders"]:
            if o["paddle_transaction_id"] == p_transaction:
                if o["status"] != "refunded":
                    o.update(status="paid", amount_paid_usd=p_amount or o["price_usd"], checkout_email=p_email)
                return dict(o)
        return None

    def use_sample_view(self, p_user, p_limit):
        self.views += 1
        return self.views <= p_limit

    def queue_scraper_job(self, p_job, p_params, p_by, p_manual_credits):
        if self.refuse: raise Exception(self.refuse)
        self.tables["scheduled_runs"].append({"id": str(uuid4()), "job": p_job, "params": p_params, "status": "queued"})
        return self.tables["scheduled_runs"][-1]["id"]

    def promote_store_results(self, p_run): return 7

    def admin_remove(self, **_): raise Exception(self.refuse)
    def admin_update_signal(self, **args):
        if self.refuse: raise Exception(self.refuse)
        return args


def store(n, signals=("no_reviews",), **more):
    return {"id": f"s{n}", "domain": f"shop{n:05}.example", "url": f"https://shop{n:05}.example", "name": f"Shop {n}",
            "status": "active", "hidden": False, "country": "USA", "niche": "Beauty", "maturity_tier": "seed",
            "contact_email": None, "current_signals": list(signals),
            "openers": {s: f"about {s}" for s in signals}, "signal_evidence": {s: {} for s in signals}, **more}


class Paddle:
    """Remembers transactions like Paddle would."""
    def __init__(self): self.made, self.status = [], {}

    def __call__(self, method, path, settings, payload=None):
        if method == "POST":
            self.made.append(payload)
            tid = f"txn_{len(self.made)}"
            self.status[tid] = "ready"
            return {"id": tid}
        if path.startswith("/customers/"):
            return {"email": "typed@paddle.example"}
        tid = path.rsplit("/", 1)[1]
        return transaction(tid, self.status[tid])


def transaction(tid, status="completed", currency="USD", subtotal="2900"):
    return {"id": tid, "status": status, "customer_id": "ctm_1",
            "details": {"totals": {"subtotal": subtotal, "discount": "0", "currency_code": currency}}}


class Api:
    """The installed TestClient does not work with this httpx version."""
    def request(self, method, url, **kwargs):
        async def go():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
                return await c.request(method, url, **kwargs)
        return asyncio.run(go())

    def __getattr__(self, method):
        return lambda url, **kwargs: self.request(method.upper(), url, **kwargs)


class Base(unittest.TestCase):
    def setUp(self):
        self.db, self.paddle, self.user = DB(), Paddle(), ME
        deps = main.app.dependency_overrides
        deps[get_supabase] = lambda: self.db
        deps[get_current_user] = deps[get_current_admin] = lambda: self.user
        deps[get_settings] = lambda: Settings(
            paddle_api_key="k", paddle_client_token="c", paddle_product_id="p",
            paddle_environment="sandbox", paddle_webhook_secret=SECRET, github_dispatch_token="t")
        self.addCleanup(deps.clear)
        patch = mock.patch.object(payment_service, "_paddle_request", self.paddle)
        patch.start(); self.addCleanup(patch.stop)
        self.api = Api()

    def order(self, expect=201, **filters):
        res = self.api.post("/api/orders", json={"signals": ["no_reviews"], **filters})
        self.assertEqual(res.status_code, expect, res.text)
        return res.json()

    def webhook(self, event_type, data, secret=SECRET):
        body = json.dumps({"event_type": event_type, "data": data}).encode()
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode(), ts.encode() + b":" + body, hashlib.sha256).hexdigest()
        return self.api.post("/api/webhooks/paddle", content=body, headers={"Paddle-Signature": f"ts={ts};h1={sig}"})

    def paid_order(self):
        o = self.order()
        tid = self.api.post(f"/api/orders/{o['id']}/checkout").json()["transaction_id"]
        self.assertEqual(self.webhook("transaction.completed", transaction(tid)).status_code, 200)
        return o["id"], tid


class CreatingOrders(Base):
    def count(self, **filters):
        return self.order(**filters)["store_count"]

    def test_all_and_any(self):
        self.db.tables["stores"] = [store(1), store(2, ["no_live_chat"]), store(3, ["no_reviews", "no_live_chat"])]
        both = {"signals": ["no_reviews", "no_live_chat"]}
        self.assertEqual(self.count(**both), 1)
        self.assertEqual(self.count(**both, match="any"), 3)

    def test_more_than_1000_stores(self):
        self.db.tables["stores"] = [store(n) for n in range(2300)]
        o = self.order()
        self.assertEqual((o["store_count"], o["price_usd"]), (2300, 575))

    def test_only_sellable_stores(self):
        self.db.tables["stores"] = [store(1), store(2, hidden=True), store(3, status="dead"),
                                    store(4, country="UK"), store(5, current_signals=None)]
        self.assertEqual(self.count(), 1)

    def test_nothing_to_sell(self):
        self.order(expect=400)
        self.assertEqual(self.db.tables["orders"], [])

    def test_refused_requests(self):
        self.db.tables["stores"] = [store(1)]
        self.order(expect=422, signals=[])
        self.order(expect=422, price_usd=1)
        self.order(expect=422, countries=["UK"])
        self.order(expect=400, signals=["no_blog_content"])

    def test_opener_matches_a_picked_signal_and_never_one_switched_off(self):
        self.db.tables["stores"] = [store(1, ["no_blog_content", "no_live_chat", "no_reviews"])]
        self.order(signals=["no_live_chat"])
        row = self.db.tables["order_rows"][0]["store"]
        self.assertEqual(row["opener"], "about no_live_chat")
        self.assertNotIn("no_blog_content", json.dumps(row))

    def test_prices(self):
        self.assertEqual(price_sheet(10, False), 29)
        self.assertEqual(price_sheet(10, True), 35)
        self.assertEqual(price_sheet(400, False), 100)


class Searching(Base):
    def post(self, path, **filters):
        return self.api.post(f"/api/search/{path}", json={"signals": ["no_reviews"], **filters})

    def test_count_matches_the_order(self):
        self.db.tables["stores"] = [store(n) for n in range(1500)] + [store(9999, hidden=True)]
        self.assertEqual(self.post("count").json(), {"count": 1500, "price_usd": 375})
        self.assertEqual(self.order()["store_count"], 1500)

    def test_no_price_for_nothing(self):
        self.assertEqual(self.post("count").json(), {"count": 0, "price_usd": None})
        self.assertEqual(self.post("count", signals=[]).status_code, 422)

    def test_samples_hide_what_is_sold(self):
        self.db.tables["stores"] = [store(n, contact_email="info@shop.example") for n in range(9)]
        res = self.post("samples")
        rows = res.json()
        self.assertEqual([r["full"] for r in rows], [True, True, False, False, False])
        self.assertNotIn("info@", res.text)
        self.assertTrue(rows[0]["opener"] and rows[0]["evidence"])
        self.assertFalse(rows[4]["opener"] or rows[4]["evidence"] or rows[4]["openers"])
        self.assertEqual(rows, self.post("samples").json())

    def test_sample_limit(self):
        self.db.views = 50
        self.assertEqual(self.post("samples").status_code, 429)

    def test_login_is_required(self):
        main.app.dependency_overrides.pop(get_current_user)
        for path in ("/api/search/count", "/api/search/samples", "/api/orders"):
            self.assertEqual(self.api.post(path, json={"signals": ["no_reviews"]}).status_code, 401)


class ScraperJobs(Base):
    def github(self, code=204):
        calls = []
        def post(url, **kw):
            calls.append((url, kw.get("json")))
            return mock.Mock(status_code=code, text="no")
        patch = mock.patch("routers.scraper_jobs.requests.post", post)
        patch.start(); self.addCleanup(patch.stop)
        return calls

    def start(self, **body): return self.api.post("/api/admin/scraper/jobs", json=body)

    def test_job_is_queued_then_sent_to_github(self):
        calls = self.github()
        job = self.start(job="discover", niche="Pets", credits=3).json()
        self.assertEqual(calls[0][1]["inputs"]["job_id"], job["id"])
        self.assertEqual(self.db.tables["scheduled_runs"][0]["params"]["credits"], 3)

    def test_refused_by_github_still_has_an_ending(self):
        self.github(404)
        self.assertEqual(self.start(job="refresh").status_code, 502)
        self.assertEqual(self.db.tables["scheduled_runs"][0]["status"], "failed")

    def test_limits(self):
        calls = self.github()
        self.assertEqual(self.start(job="discover", credits=6).status_code, 422)
        for code in ("JOB_RUNNING", "NO_CREDITS"):
            self.db.refuse = code
            self.assertEqual(self.start(job="refresh").status_code, 409)
        self.assertEqual(calls, [])

    def test_stop(self):
        calls = self.github(202)
        rows = self.db.tables["scheduled_runs"]
        rows += [{"id": str(uuid4()), "status": "queued"}, {"id": str(uuid4()), "status": "running", "github_run_id": 42}]
        states = [self.api.post(f"/api/admin/scraper/jobs/{r['id']}/stop").json()["status"] for r in rows]
        self.assertEqual(states, ["cancelled", "stopping"])
        self.assertTrue(calls[0][0].endswith("runs/42/cancel"))

    def test_publish_held_once(self):
        row = {"id": str(uuid4()), "report": {"published": {"refresh": {"run_id": "r", "held": True}}}}
        self.db.tables["scheduled_runs"].append(row)
        url = f"/api/admin/scheduled-runs/{row['id']}/publish?phase=refresh"
        self.assertEqual(self.api.post(url).json(), {"stores": 7})
        self.assertEqual(self.api.post(url).status_code, 409)


class PayingAndDownloading(Base):
    def setUp(self):
        super().setUp()
        self.db.tables["stores"] = [store(1, name='=HYPERLINK("x")'), store(2)]

    def test_nothing_is_visible_before_payment(self):
        o = self.order()
        self.assertEqual(self.api.get(f"/api/orders/{o['id']}/rows").status_code, 403)
        self.assertEqual(self.api.get(f"/api/orders/{o['id']}/export.csv").status_code, 403)
        self.assertNotIn("shop00001", self.api.get(f"/api/orders/{o['id']}").text)
        self.assertEqual(self.api.get("/api/orders").json(), [])

    def test_sheet_stays_as_bought(self):
        oid, _ = self.paid_order()
        self.db.tables["stores"].clear()
        self.db.tables["signals"][0].update(name="Renamed", is_active=False)
        csv_text = self.api.get(f"/api/orders/{oid}/export.csv").text
        self.assertIn("No reviews app", csv_text)
        self.assertIn("Shop 2", csv_text)
        self.assertIn("'=HYPERLINK", csv_text)
        self.assertEqual(len(self.api.get(f"/api/orders/{oid}/rows").json()), 2)

    def test_an_incomplete_sheet_is_an_error(self):
        oid, _ = self.paid_order()
        self.db.tables["order_rows"].pop()
        self.assertEqual(self.api.get(f"/api/orders/{oid}/export.csv").status_code, 500)

    def test_other_customers_cannot_touch_it(self):
        oid, _ = self.paid_order()
        self.user = OTHER
        for method, path in (("get", ""), ("get", "/rows"), ("get", "/export.csv"), ("post", "/checkout"), ("post", "/confirm")):
            self.assertEqual(getattr(self.api, method)(f"/api/orders/{oid}{path}").status_code, 404)
        self.assertEqual(self.api.patch(f"/api/orders/{oid}", json={"name": "x"}).status_code, 404)

    def test_price_comes_from_the_order_and_two_tabs_share_one_payment(self):
        o = self.order()
        ids = {self.api.post(f"/api/orders/{o['id']}/checkout").json()["transaction_id"] for _ in range(2)}
        self.assertEqual(ids, {"txn_1"})
        self.assertEqual(self.paddle.made[0]["items"][0]["price"]["unit_price"], {"amount": "2900", "currency_code": "USD"})

    def test_repeated_messages(self):
        oid, tid = self.paid_order()
        for event in ("transaction.paid", "transaction.completed"):
            self.assertEqual(self.webhook(event, transaction(tid)).status_code, 200)
        self.assertEqual(len(self.api.get("/api/orders").json()), 1)
        self.assertEqual(self.api.post(f"/api/orders/{oid}/checkout").status_code, 409)

    def test_confirm_waits_then_succeeds(self):
        o = self.order()
        self.assertEqual(self.api.post(f"/api/orders/{o['id']}/confirm").status_code, 409)
        self.api.post(f"/api/orders/{o['id']}/checkout")
        self.assertEqual(self.api.post(f"/api/orders/{o['id']}/confirm").status_code, 409)
        self.paddle.status["txn_1"] = "paid"
        self.assertEqual(self.api.post(f"/api/orders/{o['id']}/confirm").json()["status"], "paid")

    def test_a_payment_we_did_not_create_opens_nothing(self):
        o = self.order()
        fake = {**transaction("txn_other"), "custom_data": {"order_id": o["id"], "user_id": ME["id"]}}
        with self.assertLogs("services.payment_service", "ERROR"):
            self.assertEqual(self.webhook("transaction.completed", fake).status_code, 200)
        self.assertEqual(self.api.get(f"/api/orders/{o['id']}").json()["status"], "pending")

    def test_forged_webhook(self):
        self.assertEqual(self.webhook("transaction.completed", transaction("txn_1"), "wrong").status_code, 401)

    def test_refunds(self):
        # Paddle sends only `created` when it approves at once.
        for event in ("adjustment.created", "adjustment.updated"):
            oid, tid = self.paid_order()
            refund = {"action": "refund", "type": "partial", "status": "approved", "transaction_id": tid}
            self.webhook(event, refund)
            self.webhook(event, {**refund, "type": "full", "status": "pending_approval"})
            self.assertEqual(self.api.get(f"/api/orders/{oid}/rows").status_code, 200)
            self.webhook(event, {**refund, "type": "full"})
            self.webhook("transaction.completed", transaction(tid))
            self.assertEqual(self.api.get(f"/api/orders/{oid}/rows").status_code, 403)

    def test_expired(self):
        o = self.order()
        self.db.tables["orders"][0]["expires_at"] = "2020-01-01T00:00:00+00:00"
        self.assertEqual(self.api.get(f"/api/orders/{o['id']}").json()["status"], "expired")
        self.assertEqual(self.api.post(f"/api/orders/{o['id']}/checkout").status_code, 410)

    def test_other_currency_records_the_order_price(self):
        self.assertIsNone(payment_service._amount_usd(transaction("t", currency="INR", subtotal="250000")))


class AdminRules(Base):
    def test_rules_become_clear_messages(self):
        for code, status in (("LAST_ADMIN", 409), ("CANNOT_REMOVE_SELF", 409), ("NOT_ADMIN", 403)):
            self.db.refuse = code
            self.assertEqual(self.api.delete(f"/api/admin/admins/{uuid4()}").status_code, status)

    def test_review_skips_what_is_judged(self):
        self.db.tables["stores"] = [store(n, id=f"s{n}", current_signals=["no_reviews", "no_live_chat"]) for n in range(1200)]
        self.db.tables["signal_labels"] = [{"store_id": "s0", "signal_slug": "no_reviews", "verdict": "correct"}]
        body = self.api.get("/api/admin/review/queue?order=random&limit=100").json()
        self.assertEqual((len(body["items"]), body["waiting_stores"], body["reviewed_stores"]), (100, 1200, 1))
        items = self.api.get("/api/admin/review/queue?limit=100").json()["items"]
        self.assertNotIn("no_reviews", next(i for i in items if i["id"] == "s0")["signals"])

    def test_store_edit_is_locked(self):
        s = store(1, id=str(uuid4()))
        self.db.tables["stores"] = [s]
        self.api.patch(f"/api/admin/stores/{s['id']}", json={"niche": "Pets", "hidden": True})
        self.assertEqual((s["niche"], s["niche_locked"], s["hidden_by"]), ("Pets", True, "admin"))
        self.assertEqual(self.api.patch(f"/api/admin/stores/{s['id']}", json={"niche": "Cars"}).status_code, 422)

    def test_signal_edit(self):
        url = f"/api/admin/signals/{uuid4()}"
        self.assertEqual(self.api.patch(url, json={"is_active": False}).json()["p_changes"], {"is_active": False})
        self.assertEqual(self.api.patch(url, json={"slug": "x"}).status_code, 422)
        self.db.refuse = "TEXT_REQUIRED"
        self.assertEqual(self.api.patch(url, json={"limits": ""}).status_code, 422)


if __name__ == "__main__":
    unittest.main()

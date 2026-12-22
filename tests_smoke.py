"""Smoke-test the rebuilt API against the live database.

Read-only. Auth is overridden so endpoints can be exercised without a JWT;
everything else is the real code path against the real data.

    python tests_smoke.py
"""

import asyncio
import sys

import httpx

import main
from dependencies import get_current_admin, get_current_user

FAKE_ADMIN = {"id": "00000000-0000-0000-0000-000000000001", "email": "smoke@test"}
main.app.dependency_overrides[get_current_admin] = lambda: FAKE_ADMIN
main.app.dependency_overrides[get_current_user] = lambda: FAKE_ADMIN

failures: list[str] = []


def report(name: str, response, expect=(200,), show=None) -> None:
    ok = response.status_code in expect
    detail = ""
    if ok and show:
        try:
            detail = show(response.json())
        except Exception as exc:
            detail = f"(unparseable: {exc})"
    elif not ok:
        detail = response.text[:150].replace("\n", " ")
        failures.append(f"{name}: {response.status_code} {detail}")
    print(f"  {'ok  ' if ok else 'FAIL'} {name:<40} {response.status_code}  {detail}")


async def main_async() -> int:
    # Starlette's TestClient relies on an httpx shortcut removed in this
    # version; drive the ASGI app through an explicit async transport instead.
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://smoke",
                                 timeout=180.0) as client:

        print("-- overview --")
        report("GET /overview", await client.get("/api/admin/overview"),
               show=lambda b: (f"stores={b['stores']} obs={b['observations']} "
                               f"changes={b['changes']} rows={b['sheet_rows']} "
                               f"stale={b['stale_stores']} contactable={b['contactable_pct']}%"))

        print("\n-- stores --")
        report("GET /stores", await client.get("/api/admin/stores?page_size=5"),
               show=lambda b: f"total={b['total']} returned={len(b['items'])}")
        report("GET /stores?country=Australia",
               await client.get("/api/admin/stores?country=Australia&page_size=3"),
               show=lambda b: f"total={b['total']}")
        report("GET /stores?has_contact=true",
               await client.get("/api/admin/stores?has_contact=true&page_size=3"),
               show=lambda b: f"total={b['total']}")

        report("GET /stores?status=not_shopify",
               await client.get("/api/admin/stores?status=not_shopify&page_size=3"),
               show=lambda b: f"total={b['total']}")

        # Pick a store that actually has an observation. `status` is not a
        # proxy for that: dead / not_shopify / unreachable rows are recorded so
        # discovery stops re-buying them, and a quality-gated store is
        # legitimately `active` yet never produced one. /fingerprint correctly
        # 404s on all of those, so choosing on status alone made this test flap
        # as the mix of stored domains changed.
        resp = await client.get("/api/admin/stores?status=active&page_size=25")
        store_id = None
        if resp.status_code == 200:
            for candidate in resp.json()["items"]:
                detail = await client.get(f"/api/admin/stores/{candidate['id']}")
                if detail.status_code == 200 and detail.json()["observations"]:
                    store_id = candidate["id"]
                    break
        if store_id is None:
            failures.append("no active store with an observation to inspect")
            print("  FAIL no active store with an observation to inspect")
        else:
            report("GET /stores/{id}", await client.get(f"/api/admin/stores/{store_id}"),
                   show=lambda b: (f"observations={len(b['observations'])} "
                                   f"changes={len(b['changes'])} labels={len(b['labels'])}"))
            report("GET /stores/{id}/fingerprint",
                   await client.get(f"/api/admin/stores/{store_id}/fingerprint"),
                   show=lambda b: f"fingerprint keys={len(b.get('fingerprint') or {})}")

        print("\n-- signals --")
        report("GET /signals", await client.get("/api/admin/signals"),
               show=lambda b: (f"n={len(b['signals'])} pop={b['population']} "
                               f"min_score={b['min_score']} | " +
                               ", ".join(f"{s['slug'].replace('no_','')}={s['fires_pct']}%"
                                         for s in b["signals"][:4])))

        print("\n-- review (requires migration 05) --")
        report("GET /review/queue", await client.get("/api/admin/review/queue?limit=5"),
               expect=(200, 500),
               show=lambda b: f"items={len(b['items'])} unlabelled={b['unlabelled_total']}")
        report("GET /review/accuracy", await client.get("/api/admin/review/accuracy"),
               expect=(200, 500),
               show=lambda b: f"signals={len(b['signals'])} labels={b['total_labels']}")

        print("\n-- sheets --")
        report("POST /sheets/build (score>=8 + contact)",
               await client.post("/api/admin/sheets/build",
                                 json={"countries": ["Australia"], "min_score": 8,
                                       "require_contact": True, "persist": False}),
               show=lambda b: f"total={b['total']} distinct_angles={b['distinct_angles']}")
        report("POST /sheets/build (ungated)",
               await client.post("/api/admin/sheets/build",
                                 json={"countries": ["Australia"], "min_score": 0,
                                       "persist": False}),
               show=lambda b: f"total={b['total']} distinct_angles={b['distinct_angles']}")
        report("GET /sheets", await client.get("/api/admin/sheets"),
               show=lambda b: f"n={len(b)}")

        print("\n-- changes / orders / scraper --")
        report("GET /changes", await client.get("/api/admin/changes?limit=5"),
               show=lambda b: f"items={len(b['items'])}")
        report("GET /orders", await client.get("/api/admin/orders"),
               show=lambda b: f"items={len(b['items'])} usd={b['revenue_usd']}")
        report("GET /scraper/quota", await client.get("/api/admin/scraper/quota"),
               show=lambda b: f"consumed={b['consumed']}/{b['limit']} ({b['month']})")
        report("GET /scraper/history", await client.get("/api/admin/scraper/history?limit=3"),
               show=lambda b: f"runs={len(b)}")
        report("GET /scraper/detector-status",
               await client.get("/api/admin/scraper/detector-status"),
               show=lambda b: (f"version={b['detector_version']} "
                               f"stale={b['stale_version_stores']}/{b['scored_stores']}"))
        report("GET /refresh/preview", await client.get("/api/admin/refresh/preview?limit=5"),
               show=lambda b: (f"threshold={b['threshold_days']}d total={b['total']} "
                               f"cap={b['batch_cap']} credits={b['serpapi_credits']}"))

        print("\n-- scheduled runs (requires migration 08) --")
        runs = await client.get("/api/admin/scheduled-runs?limit=3")
        report("GET /scheduled-runs", runs,
               show=lambda b: f"runs={len(b.get('items') or [])} "
                              f"weekly={b['month']['weekly_credits_used']}/{b['month']['weekly_credits_budget']} "
                              f"next={b['schedule']['next_run_at']}")
        items = (runs.json().get("items") or []) if runs.status_code == 200 else []
        if items:
            report("GET /scheduled-runs/{id}",
                   await client.get(f"/api/admin/scheduled-runs/{items[0]['id']}"),
                   show=lambda b: f"status={b.get('status')} report_keys={sorted((b.get('report') or {}).keys())}")
        report("GET /scheduled-runs/{bad id}",
               await client.get("/api/admin/scheduled-runs/not-a-uuid"), expect=(404,))
        # POST /scheduled-runs/dispatch is deliberately not exercised: it starts
        # a real GitHub workflow that spends SerpAPI credits.

        print("\n-- public --")
        report("GET /api/catalog", await client.get("/api/catalog"),
               show=lambda b: (f"niches={len(b['niches'])} countries={len(b['countries'])} "
                               f"signals={len(b['signals'])}"))
        report("POST /api/sheet-preview",
               await client.post("/api/sheet-preview",
                                 json={"countries": ["Australia"], "min_score": 8,
                                       "require_contact": True}),
               show=lambda b: (f"total={b['total_count']} preview={len(b['items'])} "
                               f"usd={b['price_usd']}"))

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S):")
        for failure in failures:
            print("  -", failure)
        return 1
    print("All smoke checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main_async()))

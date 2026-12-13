"""A free static site from Render's public create-react-app example, built with a no-op command so a
deploy costs seconds. Exercises the service's sub-resources: env vars, secret files, headers, routes,
deploys, events, custom domains, its notification override and log stream override, a cache purge,
suspend/resume, and linking an env group."""
import time

from . import delete, name, try_step, wait_for

REPO = "https://github.com/render-examples/create-react-app"


def run(c, run_id):
    created = c.ok("post", "/services", json_body={
        "type": "static_site", "name": name(run_id, "srv"), "ownerId": c.owner,
        "repo": REPO, "branch": "master", "autoDeploy": "no",
        "envVars": [{"key": "CONFORMANCE_A", "value": "a"}],
        "serviceDetails": {"buildCommand": "echo conformance", "publishPath": "public"},
    })
    svc = created.get("service", created)
    sid = svc["id"]
    c.ledger.add(sid, "service", f"/services/{sid}", svc.get("name"))
    evg = None
    try:
        c.ok("get", f"/services/{sid}")
        try_step("rename", lambda: c.ok("patch", f"/services/{sid}", json_body={"name": name(run_id, "srv-renamed")}))

        # Env vars
        try_step("put all vars", lambda: c.ok("put", f"/services/{sid}/env-vars",
                                              json_body=[{"key": "CONFORMANCE_A", "value": "a"}, {"key": "CONFORMANCE_B", "value": "b"}]))
        try_step("put var", lambda: c.ok("put", f"/services/{sid}/env-vars/CONFORMANCE_C", json_body={"value": "c"}))
        c.request("get", f"/services/{sid}/env-vars")
        c.request("get", f"/services/{sid}/env-vars/CONFORMANCE_C")
        c.request("delete", f"/services/{sid}/env-vars/CONFORMANCE_C")

        # Secret files (the PUT's status and body are both documented wrongly; see section D/E)
        try_step("put all files", lambda: c.ok("put", f"/services/{sid}/secret-files",
                                               json_body=[{"name": "conformance-a.txt", "content": "a"}]))
        try_step("put file", lambda: c.ok("put", f"/services/{sid}/secret-files/conformance-b.txt", json_body={"content": "b"}))
        c.request("get", f"/services/{sid}/secret-files")
        c.request("get", f"/services/{sid}/secret-files/conformance-b.txt")
        c.request("delete", f"/services/{sid}/secret-files/conformance-b.txt")

        # Headers
        h = try_step("add header", lambda: c.ok("post", f"/services/{sid}/headers",
                                                json_body={"path": "/*", "name": "X-Conformance", "value": "1"}))
        c.request("get", f"/services/{sid}/headers")
        try_step("put headers", lambda: c.ok("put", f"/services/{sid}/headers",
                                             json_body=[{"path": "/*", "name": "X-Conformance", "value": "2"}]))
        for item in c.list_all(f"/services/{sid}/headers"):
            if isinstance(item, dict) and item.get("id"):
                c.ledger.add(item["id"], "header")
                c.request("delete", f"/services/{sid}/headers/{item['id']}")

        # Routes
        try_step("add route", lambda: c.ok("post", f"/services/{sid}/routes",
                                           json_body={"type": "redirect", "source": "/old", "destination": "/new"}))
        try_step("add route 2", lambda: c.ok("post", f"/services/{sid}/routes",
                                             json_body={"type": "rewrite", "source": "/a/*", "destination": "/index.html"}))
        routes = [r for r in c.list_all(f"/services/{sid}/routes") if isinstance(r, dict) and r.get("id")]
        for r in routes:
            c.ledger.add(r["id"], "route")
        if routes:
            try_step("patch route", lambda: c.ok("patch", f"/services/{sid}/routes/{routes[-1]['id']}", json_body={"priority": 0}))
        try_step("put routes", lambda: c.ok("put", f"/services/{sid}/routes",
                                            json_body=[{"type": "redirect", "source": "/old", "destination": "/new"}]))
        for r in [r for r in c.list_all(f"/services/{sid}/routes") if isinstance(r, dict) and r.get("id")]:
            c.ledger.add(r["id"], "route")
            c.request("delete", f"/services/{sid}/routes/{r['id']}")

        # Env group link and unlink (unlink is documented 204; Render has sent 200)
        g = c.ok("post", "/env-groups", json_body={"name": name(run_id, "srv-evg"), "ownerId": c.owner, "envVars": []})
        evg = g["id"]
        c.ledger.add(evg, "env-group", f"/env-groups/{evg}", g.get("name"))
        try_step("link", lambda: c.ok("post", f"/env-groups/{evg}/services/{sid}"))
        c.request("get", f"/env-groups/{evg}")
        try_step("unlink", lambda: c.ok("delete", f"/env-groups/{evg}/services/{sid}"))

        # Deploys: the creation deploy, then one more, then cancel it (which may already be too late)
        if created.get("deployId"):
            wait_for(c, f"/services/{sid}/deploys/{created['deployId']}", "status",
                     {"live", "build_failed", "update_failed", "canceled", "deactivated"}, timeout=300)
        d = try_step("deploy", lambda: c.ok("post", f"/services/{sid}/deploys", json_body={"clearCache": "do_not_clear"}))
        if isinstance(d, dict) and d.get("id"):
            c.ledger.add(d["id"], "deploy")  # this run triggered it, so the guard lets it be cancelled
            c.request("post", f"/services/{sid}/deploys/{d['id']}/cancel")
            c.request("get", f"/services/{sid}/deploys/{d['id']}")
        c.request("get", f"/services/{sid}/deploys")
        c.request("get", f"/services/{sid}/events")

        # Custom domains. The domain is never verified (nobody points DNS at it), which is fine:
        # verify only asks Render to look again.
        domain = f"{name(run_id, 'dom')}.example.com"
        added = try_step("add domain", lambda: c.ok("post", f"/services/{sid}/custom-domains", json_body={"name": domain}))
        for d in added if isinstance(added, list) else [added] if isinstance(added, dict) else []:
            if isinstance(d, dict) and d.get("id"):
                c.ledger.add(d["id"], "custom-domain")  # deleted with the service
                c.request("get", f"/services/{sid}/custom-domains/{d['id']}")
        c.request("get", f"/services/{sid}/custom-domains")
        c.request("get", f"/services/{sid}/custom-domains/{domain}")
        c.request("post", f"/services/{sid}/custom-domains/{domain}/verify")
        c.request("delete", f"/services/{sid}/custom-domains/{domain}")

        # Per-service settings: a notification override and a log stream override. Both go with
        # the service, but each is put back to its default first so the DELETE is exercised.
        c.request("get", f"/notification-settings/overrides/services/{sid}")
        try_step("notification override", lambda: c.ok("patch", f"/notification-settings/overrides/services/{sid}",
                                                        json_body={"notificationsToSend": "failure",
                                                                   "previewNotificationsEnabled": "false"}))
        c.request("get", f"/notification-settings/overrides/services/{sid}")
        try_step("notification override reset", lambda: c.ok("patch", f"/notification-settings/overrides/services/{sid}",
                                                              json_body={"notificationsToSend": "default",
                                                                         "previewNotificationsEnabled": "default"}))
        c.request("get", f"/logs/streams/resource/{sid}")
        try_step("log stream override", lambda: c.ok("put", f"/logs/streams/resource/{sid}", json_body={"setting": "drop"}))
        c.request("get", f"/logs/streams/resource/{sid}")
        c.request("delete", f"/logs/streams/resource/{sid}")

        # Documented for web services with caching on; what a static site answers is a finding too.
        c.request("post", f"/services/{sid}/cache/purge")

        # Routes on a static site are fine; suspend/resume
        try_step("suspend", lambda: c.ok("post", f"/services/{sid}/suspend"))
        time.sleep(5)
        c.request("get", f"/services/{sid}")
        try_step("resume", lambda: c.ok("post", f"/services/{sid}/resume"))
        c.request("get", f"/services/{sid}")
    finally:
        if evg:
            delete(c, f"/env-groups/{evg}")
        delete(c, f"/services/{sid}")

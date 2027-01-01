"""Static safety preflight for the committed n8n intake template.

AI-assisted checks, standard library only. These inspect JSON; they do not
import, activate or execute n8n, contact the API, or prove runtime security.
"""
import json
import unittest
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parents[1] / "integrations/n8n/n8n_intake.json"


class TestN8nTemplate(unittest.TestCase):
    def setUp(self):
        self.workflow = json.loads(TEMPLATE.read_text(encoding="utf-8"))
        self.nodes = {node["name"]: node for node in self.workflow["nodes"]}
        self.assertEqual(len(self.nodes), len(self.workflow["nodes"]))

    def test_inactive_template_without_saved_credentials_or_retry_flags(self):
        # Fail closed on new template fields until they have been reviewed.
        # This also excludes saved credentials, pinned payloads and an
        # implicit retryOnFail or continueOnFail at node level.
        self.assertEqual(set(self.workflow), {
            "name", "nodes", "connections", "active", "settings",
        })
        self.assertIs(self.workflow["active"], False)
        self.assertEqual(self.workflow["settings"], {"executionOrder": "v1"})
        common = {"parameters", "id", "name", "type", "typeVersion", "position"}
        for name, node in self.nodes.items():
            with self.subTest(node=name):
                allowed = common | ({"webhookId"} if name == "Webhook" else set())
                self.assertEqual(set(node), allowed)
        self.assertEqual(len({n["id"] for n in self.nodes.values()}), len(self.nodes))

    def test_only_three_expected_nodes_and_one_linear_route(self):
        self.assertEqual(
            {name: (node["type"], node["typeVersion"])
             for name, node in self.nodes.items()},
            {
                "Webhook": ("n8n-nodes-base.webhook", 2),
                "Account upsert": ("n8n-nodes-base.httpRequest", 4.2),
                "Return API status and body": ("n8n-nodes-base.respondToWebhook", 1.4),
            },
        )
        self.assertEqual(self.workflow["connections"], {
            "Webhook": {"main": [[{"node": "Account upsert", "type": "main", "index": 0}]]},
            "Account upsert": {"main": [[{
                "node": "Return API status and body", "type": "main", "index": 0,
            }]]},
        })

    def test_authenticated_loopback_and_status_body_forwarding(self):
        # Exact parameter allowlists rule out an accidental external URL,
        # embedded literal header, or body rewrite. Expressions are checked
        # as strings; their n8n semantics still require a native runtime.
        self.assertEqual(self.nodes["Webhook"]["parameters"], {
            "httpMethod": "POST",
            "path": "industrial-growth-intake",
            "authentication": "headerAuth",
            "responseMode": "responseNode",
            "options": {},
        })
        self.assertEqual(self.nodes["Account upsert"]["parameters"], {
            "method": "POST",
            "url": "http://127.0.0.1:8766/webhook/accounts",
            "authentication": "genericCredentialType",
            "genericAuthType": "httpHeaderAuth",
            "sendBody": True,
            "specifyBody": "json",
            "jsonBody": "={{ $json.body }}",
            "options": {"response": {"response": {
                "fullResponse": True,
                "neverError": True,
                "responseFormat": "json",
            }}},
        })
        self.assertEqual(self.nodes["Return API status and body"]["parameters"], {
            "respondWith": "json",
            "responseBody": "={{ $json.body }}",
            "options": {"responseCode": "={{ $json.statusCode }}"},
        })


if __name__ == "__main__":
    unittest.main()

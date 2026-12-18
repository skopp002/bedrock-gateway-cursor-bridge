"""Small server-rendered pages for the Okta sign-in flow."""

from __future__ import annotations

from html import escape

_STYLE = """
body{font-family:-apple-system,system-ui,sans-serif;max-width:760px;margin:48px auto;
padding:0 20px;color:#1f2328;line-height:1.5}
code,pre{background:#f6f8fa;border-radius:6px;padding:2px 6px;font-size:14px}
pre{padding:14px;overflow-x:auto;word-break:break-all;white-space:pre-wrap}
.warn{background:#fff8c5;border:1px solid #d4a72c;border-radius:6px;padding:10px 14px}
.err{background:#ffebe9;border:1px solid #ff8182;border-radius:6px;padding:10px 14px}
li{margin:6px 0} a.button{display:inline-block;background:#0969da;color:#fff;
padding:8px 16px;border-radius:6px;text-decoration:none}
"""


def _page(title: str, body: str) -> str:
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{escape(title)}"
            f"</title><style>{_STYLE}</style></head><body>{body}</body></html>")


def landing_page() -> str:
    return _page("Bedrock Gateway for Cursor", """
<h1>Bedrock Gateway for Cursor</h1>
<p>Sign in with Okta to get your personal bridge token for Cursor. Every request you
make is attributed to you and governed by your organization's Bedrock Gateway policy.</p>
<p><a class="button" href="/login">Sign in with Okta</a></p>""")


def token_page(*, bridge_token: str, subject: str, base_url: str, aliases: list[str]) -> str:
    alias_items = "".join(f"<li><code>{escape(a)}</code></li>" for a in aliases) or (
        "<li><em>The gateway lists no models for you right now. Ask your platform team "
        "to check the gateway policy.</em></li>")
    return _page("Your Cursor bridge token", f"""
<h1>Signed in as {escape(subject)}</h1>
<p>This is your personal bridge token. <strong>It is shown only once.</strong>
Treat it like a password; it lets requests run under your identity.</p>
<pre id="t">{escape(bridge_token)}</pre>
<h2>Configure Cursor (Settings &rarr; Models)</h2>
<ol>
<li><strong>OpenAI API Key</strong> &rarr; <em>API Key</em>: paste the token above, then turn
  <em>Use OpenAI API Key</em> on.</li>
<li><strong>Override OpenAI Base URL</strong>: on, and set <em>Base URL</em> to
  <code>{escape(base_url)}/v1</code></li>
<li><strong>Anthropic API Key</strong>: leave empty. Cursor sends every model named
  <code>claude-*</code> there, which bypasses the gateway.</li>
<li><strong>AWS Bedrock</strong>: leave off. It calls Bedrock directly, not through the gateway.</li>
<li>Add these models (the ones the gateway policy gives you) as custom models and
  select one in chat or agent:<ul>{alias_items}</ul></li>
</ol>
<p class="warn">If your Okta session ends (you're deactivated, or the refresh token
expires), Cursor will get an error telling you to sign in here again.</p>""")


def error_page(message: str) -> str:
    return _page("Sign-in failed", f"""
<h1>Sign-in failed</h1><p class="err">{escape(message)}</p>
<p><a href="/login">Try again</a></p>""")

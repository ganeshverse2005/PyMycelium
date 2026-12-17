# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for security problems.

Use GitHub's private reporting instead: **Security → Report a vulnerability** on
<https://github.com/ganeshverse2005/PyMycelium/security>. You'll get a reply within 7 days.

## How PyMycelium protects you

* The analyzer **only reads** source files with Python's `ast` parser. It never imports or runs your code.
* It listens on `127.0.0.1` only and rejects requests whose `Host` or `Origin` isn't this computer, which blocks DNS rebinding and cross-site requests.
* When started by the VS Code extension, every API call needs a random per-session token.
* Nothing is uploaded. The page loads its code viewer from a pinned Monaco release on jsDelivr, and a Content-Security-Policy restricts everything else to the local server.
* Cached analyses are stored as JSON, never pickle, so a tampered cache file cannot execute code.

## Supported versions

Only the latest release on the Visual Studio Marketplace receives fixes.

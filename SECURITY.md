# Security

## Reporting a problem

Please report security problems privately, through GitHub: open the repository's
**Security** tab and choose **Report a vulnerability**. Do not open a public issue.

Say what is affected, how to reproduce it and what an attacker gains. We will answer
within a week, keep you informed, and credit you in the release notes unless you prefer
otherwise.

## Supported versions

Fixes go into the latest release. DirHive is young (0.x): please upgrade to the newest
version before reporting.

## How DirHive protects files

So that you can judge what counts as a vulnerability:

- **Locations are walls.** Every path from a request is walked one part at a time with
  `O_NOFOLLOW`; symbolic links are never followed, `..` is refused, and the hidden
  `.dirhive` folder (trash, temporary files) cannot be reached through the API, in any
  letter case. Locations cannot be inside one another. Reaching anything outside a
  location, or a location without access to it, is a vulnerability.
- **Background jobs run with the access their user has now.** A queued job is checked
  again when a worker takes it and is not run if its starter has lost the access it needs
  or their account was turned off (a job already running is not stopped, and index runs
  are the location's own). A retried job is checked again like a new request, and a copy
  or move is shown only to users who can see both locations.
- **Access is checked per location**: read, write or manage, given by an administrator.
  Administrators are trusted with everything, including the server's folders they add as
  locations, and with the plugins they install.
- **Untrusted files are handled in limited child processes.** Thumbnails (Pillow,
  ffmpeg), archive listing and extraction (Python, 7-Zip) run with memory, CPU, time and
  file size limits, from a file the server opened itself, and without the server's
  environment (its database address, plugin settings). Pillow reads only ordinary picture
  formats and ffmpeg only video containers. 7-Zip is used from version 22 and is never
  asked to extract a link: it is told the regular files, each by name, so what it makes
  does not depend on its own check of where a link leads (which had a hole before 25.01,
  CVE-2025-55188; a newer 7-Zip is still the better one to have). Extraction writes into
  a hidden folder, leaves out links, special files and unsafe names, removes what is a
  link all the same (hard links too), drops setuid and setgid bits, and only then moves
  the result into place, never replacing anything. Copies never keep setuid or setgid
  bits either.
- **Browsers get files in a sandbox.** Files shown in the browser are served with a
  `sandbox` Content Security Policy (PDF files with `frame-ancestors 'self'`), and the
  interface itself runs under `default-src 'self'`.
- **Sessions** are random tokens stored as hashes, sent in an `HttpOnly`, `SameSite=Lax`,
  `Secure` cookie, with a CSRF token for every change. API tokens are stored as hashes
  too. A password set by an administrator ends the user's sessions and revokes their API
  tokens; changing your own password ends your other sessions, and your tokens stay until
  you revoke them. An API token cannot change the password or two-step sign-in, see or
  end sessions, or touch other tokens. Sign-in attempts are limited per user name and
  address, per address and per user name, so that no single address can lock anyone out;
  an IPv6 address counts as its /64 network. Where a signed-in user is asked for the
  password or a code again, wrong answers are limited too. Every change is written to the
  audit log.
- **Two ways in without a session.** A share link gives the item shared and nothing else
  (for a link that collects files, not even a listing), and only while it is valid and
  its owner still has access; wrong share passwords are limited per link and address,
  and per link. WebDAV at `/dav/` takes only WebDAV passwords, which the REST API
  refuses, and gives each one the access of its user (or less, for a read-only one).
- **Plugin routes need a signed-in user** unless the plugin marks them public.

Out of scope: problems that need administrator access, a malicious plugin, or control of
the server itself; denial of service by a signed-in user with write access filling the
disk.

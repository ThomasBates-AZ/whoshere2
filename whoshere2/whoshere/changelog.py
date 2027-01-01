"""Revision history shown in the page footer.

Add a new entry at the TOP for every release and bump __version__ in __init__.py to match
(a test checks they agree). Minor version (2.1 -> 2.2) for small and most changes,
major version (2.x -> 3.0) for big ones.
"""

CHANGELOG = [
    {
        "version": "3.15.0",
        "date": "2027-01-01",
        "changes": [
            "New Board layout: a big count of people on campus with an All clear / Not clear to arm badge, faces of everyone on campus, a timeline of today's arrivals and departures, and a Not here list",
            "The Ironwood Church logo now appears in the top bar on every page and, faintly, behind the count on the Board",
            "On phones the faces scroll sideways and the count fills the top of the screen; on a computer the timeline and Not here list sit side by side",
            "Tap a face, a name in the timeline or a name in Not here to open that person's history. Full history opens today's History",
            "Here? people show last among the faces with an amber ring and when their phone was last seen",
            "Help describes the new layout",
        ],
    },
    {
        "version": "3.14.0",
        "date": "2026-12-31",
        "changes": [
            "New Settings admin page: change the board's title and address, timing, staff Wi-Fi networks, Add my phone, sign-in rules, church network subnets, Google Chat, history and privacy details in the browser. Changes take effect when you save, with no redeploy",
            "Only someone signed in with the admin password can open Settings; admins who signed in with Google can't",
            "Existing environment variables still apply until a setting is changed in the browser. After that the browser's value wins, and Reset goes back to the server's value",
            "Values are checked before they're saved, and shortening the history asks first because it deletes older entries",
            "New switch in Settings to show or hide the Wi-Fi network name on the Board, History, Devices, /api/status and in Google Chat answers",
            "Backups include the settings changed in the browser, except the registration code. Importing them needs the admin password sign-in",
        ],
    },
    {
        "version": "3.13.0",
        "date": "2026-12-10",
        "changes": [
            "New Privacy page at /privacy: what Who's Here collects, how it's used, who can see it and how long it's kept. Google asks for it when sign-in is open to accounts outside ironwoodchurch.org",
            "The privacy page is always public, even with Google sign-in on, so Google can check it; it's linked from every page's footer and from the sign-in page",
            "The page fills in the real settings: history kept (HISTORY_DAYS), unassigned devices kept (DEVICE_RETENTION_DAYS), sign-in length, and whether Google Chat is on",
            "New settings ORG_NAME (who runs the board, default Ironwood Church) and PRIVACY_CONTACT (email shown for privacy questions)",
        ],
    },
    {
        "version": "3.12.0",
        "date": "2026-12-10",
        "changes": [
            "New setting LOCAL_NETWORKS: anyone on those subnets (the church network) sees the board, History and Help without signing in. Admin pages still need a sign-in",
            "A visitor only counts as on the church network if any reverse proxy in front is listed in FORWARDED_ALLOW_IPS, so people on the internet can't look local",
            "New Access admin page: add Google accounts outside ironwoodchurch.org (like a Gmail address) that can sign in, each view only or admin",
            "Removing someone on the Access page signs them out the next time they open the board; changing view only/admin takes effect right away",
            "Status shows whether your address counts as the church network, and backups include the Access list",
        ],
    },
    {
        "version": "3.11.0",
        "date": "2026-12-07",
        "changes": [
            "Fixed Google sign-in failing with \"redirect_uri_mismatch\" behind a reverse proxy: the return address sent to Google now always uses https (except for localhost)",
        ],
    },
    {
        "version": "3.10.0",
        "date": "2026-12-07",
        "changes": [
            "New setting GOOGLE_LOGIN: when on, staff must sign in with their Google Workspace account to see the board, History, Help and /api/status",
            "GOOGLE_LOGIN_ALLOWED picks who can sign in: @domains (Workspace accounts only) and/or individual email addresses for people outside the domain",
            "A Google sign-in lasts 30 days from when it happened (GOOGLE_LOGIN_DAYS), then the board asks again",
            "Admins still sign in with ADMIN_PASSWORD; VIEW_PASSWORD is ignored while Google sign-in is on. Add my phone and Google Chat work as before",
        ],
    },
    {
        "version": "3.9.0",
        "date": "2026-12-03",
        "changes": [
            "Teams: group people into teams (Worship, Office...) on the new Teams admin page; someone can be on more than one",
            "The board shows a button for each team with how many of its members are here (\"Worship 2/5\"); tap one to see just that team. The \"All clear\" banner still covers the whole campus",
            "Pick a person's teams on their page; the People list shows each person's teams",
            "Add my phone lets staff tick their team(s) when they sign up",
            "Add my phone's \"phone wasn't found\" message now says to wait 10–15 minutes before trying again",
            "History can be filtered by team, /api/status takes ?team= and lists teams, and backups include teams",
        ],
    },
    {
        "version": "3.8.0",
        "date": "2026-12-01",
        "changes": [
            "The \"Not clear\" banner on the board no longer repeats everyone's name; it shows the count, points to the list below, and says how many are probably leaving",
        ],
    },
    {
        "version": "3.7.0",
        "date": "2026-11-30",
        "changes": [
            "The board's address is now https://whoshere.ironwoodchurch.org: BOARD_URL defaults to it, so Google Chat replies and the printable cheat sheets link there",
            "README, .env.example and the cheat-sheet tool use the new address in their examples and setup steps",
        ],
    },
    {
        "version": "3.6.0",
        "date": "2026-11-24",
        "changes": [
            "The repository is now private",
            "The icon at the top of Google Chat answers is now a setting (CHAT_AVATAR_URL), since GitHub links don't work for a private repository; with none set, answers simply have no icon",
            "README: how to give Portainer a read-only GitHub token for the private repository",
        ],
    },
    {
        "version": "3.5.0",
        "date": "2026-11-24",
        "changes": [
            "Removed real names, Wi-Fi network names and hostnames from the examples, tests and screenshots; they now use made-up ones",
            "README screenshots updated to the current look",
        ],
    },
    {
        "version": "3.4.0",
        "date": "2026-11-23",
        "changes": [
            "Google Chat answers are now cards: one row per person, with the name in bold, where they are above and since when below",
            "The all-clear headline is coloured (green, red or orange), and cards have an \"Open the board\" button when BOARD_URL is set",
            "/whoshere Taylor and /history get the same one-row-per-entry layout",
            "If Chat won't take a card, the plain-text answer puts each person on their own line",
        ],
    },
    {
        "version": "3.3.0",
        "date": "2026-11-22",
        "changes": [
            "Pull down to refresh when the board is opened from a phone's home screen",
            "\"↻ Refresh now\" at the bottom of the board",
            "The Board and History refresh themselves when you switch back to them after 30 seconds or more",
        ],
    },
    {
        "version": "3.2.0",
        "date": "2026-11-21",
        "changes": [
            "New Help tab: a plain-language guide to reading the board, checking before you arm, History, setting up your phone, and Google Chat",
            "Printable one-page cheat sheets (quick guide and Google Chat guide) with your board's address, with a Print / Save as PDF button",
            "Click a person's name on the Board or in History to see their arrivals and departures, with where they are right now",
            "Better on iPhone and Android: the board and History show one card per person, and the menu is a single swipeable row",
            "Add the board to your phone's home screen to open it like an app; Help explains how on iPhone and Android",
        ],
    },
    {
        "version": "3.1.0",
        "date": "2026-11-20",
        "changes": [
            "Google Chat: the board link in replies is now a plain address (\"Board: http://…\"), fixing a broken link that included \"|Open the board\"",
        ],
    },
    {
        "version": "3.0.0",
        "date": "2026-11-20",
        "changes": [
            "Google Chat app: /whoshere lists who's on campus, /whoshere Taylor looks people up by name",
            "/allclear answers \"is it safe to arm?\": all clear, who's still here (and who may be leaving), or can't confirm when UniFi data is stale",
            "/history shows today's arrivals and departures, for everyone or one person",
            "In a direct message, plain words work too: \"all clear?\", a name, \"history\", \"help\"",
            "Connects through Google Pub/Sub, so nothing on your network is opened to the internet",
            "In shared spaces, replies go only to the person who asked (GOOGLE_CHAT_PRIVATE_REPLIES)",
            "Optional GOOGLE_CHAT_ALLOWED limits who can use it; BOARD_URL adds a link to the board",
            "New Google Chat admin page: upload the service account key, test it, see connection status and the commands to set up",
        ],
    },
    {
        "version": "2.6.0",
        "date": "2026-11-19",
        "changes": [
            "New NETWORK_MODE setting: set it to host so \"Add my phone\" sees each phone's real address (needed on Synology, where Docker's bridge network hides it)",
            "PORT sets the board's port in host mode",
            "Status page shows the address the server sees for your browser, and warns when it's only Docker's internal address",
            "\"Add my phone\" explains the problem instead of just saying the phone wasn't found",
        ],
    },
    {
        "version": "2.5.0",
        "date": "2026-11-19",
        "changes": [
            "Shows which Wi-Fi network each person is on, next to their location on the board, Devices and History (turn off with SHOW_WIFI_NETWORK=false)",
            "New WIFI_NETWORKS setting for your staff networks: the Devices list hides phones on other networks, such as guest Wi-Fi",
            "\"Add my phone\" names every staff network, asks phones on a guest network to switch first, and gives private-address steps for the network the phone is on",
            "Status page shows which networks are watched and whether UniFi is providing network names",
            "Exports include the Wi-Fi network in history",
        ],
    },
    {
        "version": "2.4.0",
        "date": "2026-11-19",
        "changes": [
            "Deploys straight from GitHub as a Portainer stack: settings go in the stack's Environment variables, no .env file needed",
            "docker-compose.yml still reads a .env file for Synology Container Manager and plain Docker Compose; unset settings use their defaults",
            "Board port can be changed with HOST_PORT (default 8085)",
            "GitHub Actions now runs the tests and publishes a ready-made image (ghcr.io/thomasbates-az/whoshere2) on every merge to main",
            "README: Portainer setup steps",
        ],
    },
    {
        "version": "2.3.0",
        "date": "2026-11-19",
        "changes": [
            "New Backup page: export people, their devices, custom location names and hidden devices to a file, optionally with history",
            "Import an export file on a new server, either adding to what's there or replacing everything",
            "The Backup page also imports a v1 users.txt (moved from the People page)",
            "Command-line export and import for moving servers from a terminal",
            "Revision history is now its own page, linked from the footer, and marks the version that's running",
        ],
    },
    {
        "version": "2.2.0",
        "date": "2026-11-19",
        "changes": [
            "\"Here?\" (not seen for a few minutes, may be leaving) is now shown in yellow instead of green",
            "The banner marks those people in yellow too, with when they were last seen",
        ],
    },
    {
        "version": "2.1.0",
        "date": "2026-11-19",
        "changes": [
            "Staff can add their own phone at /register while on the staff Wi-Fi (turn on with SELF_REGISTER)",
            "Registration refuses private Wi-Fi addresses and shows iPhone and Android steps to turn them off",
            "Optional REGISTER_CODE so only staff who know the code can register",
            "Reverse proxy addresses are trusted only from FORWARDED_ALLOW_IPS",
            "Revision history added to the page footer",
            "Credit line now reads \"By Thomas Bates\"",
        ],
    },
    {
        "version": "2.0.0",
        "date": "2026-11-12",
        "changes": [
            "Rewritten as a Docker container (Python, SQLite) to run on a Synology NAS or any Docker host",
            "\"All clear to arm\" banner; says \"Can't confirm\" when UniFi data is out of date",
            "History of arrivals and departures, filterable by person and date range",
            "Devices are discovered from UniFi and assigned to people from a list; name matches are suggested",
            "Access point names come from UniFi automatically, with optional display names",
            "10-minute grace period before someone counts as gone, so dozing phones don't flicker",
            "Sign in to UniFi with an API key (Network 9+), or username and password",
            "Import people from the v1 users.txt",
        ],
    },
    {
        "version": "1.5",
        "date": "2020-05-26",
        "changes": ["Original PHP version (github.com/batesta/whoshere)"],
    },
]

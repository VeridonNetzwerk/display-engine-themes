# Display Engine Themes

**Themes for [Display Engine](https://github.com/VeridonNetzwerk/display-engine) only**, the free
program for small USB PC displays. This collection appears in Display Engine in the **"Discover"**
tab.

> The files here are `.detheme` packages. They work **only in Display Engine**, not in the apps of
> the display manufacturers (TURZX, Turing, WeAct, Thermalright …) and not in Wallpaper Engine.
> Themes from vendor apps can be converted in Display Engine in the "Converter" tab.

## Using themes

Open the **Discover** tab in Display Engine, select a theme, **Download**. Done,
it then appears in the library. Free, no account required.

## Sharing your own theme

1. In Display Engine, select the theme in the **Library** and click
   **"Share to "Discover" …"** on the right.
2. The first time, **sign in with GitHub**: The program shows a code that you confirm on
   github.com. Display Engine only reads your public name, it does not get access to
   your repositories.
3. Enter name, description and keywords, confirm that you have the rights,
   **Upload**. You can see the status afterwards in the same window under "Your submissions".

In detail: [EINREICHEN.md](EINREICHEN.md).

## How the collection stays clean

Nothing becomes public automatically. Every submission goes through two stages.

1. **Automatic check** on upload ([`server/`](server), [`tools/detheme.py`](tools/detheme.py)):
   - only `theme.json`, `preview.png` and files under `assets/`, no paths leading outside;
   - only images, fonts, videos and sounds, and every file must match its
     extension **according to its content** (a renamed `.exe` gets caught);
   - limits against oversized files and ZIP bombs, `theme.json` against the
     [JSON schema](tools/detheme-1.schema.json);
   - spam protection: sign-in with GitHub, account at least 7 days old, at most 3 themes per
     account in review at the same time, at most 10 per day; banned accounts can no longer
     upload anything.
2. **Manual approval:** The administration reviews the preview in the server dashboard, every
   image, video and sound as well as all texts, and approves, rejects with a reason, or
   bans the account. Only after approval does the server write the theme into this repository,
   and it appears in "Discover".

Themes are pure data: the Display Engine never executes code from a theme and checks every
downloaded file once more (SHA-256 checksum and the same check as when opening a
file).

**Found something that doesn't belong here?** →
[Report a theme](../../issues/new?template=melden.yml). A theme is removed by deleting its files;
the list then rebuilds itself afterwards.

## Structure

```
index.json            List for "Discover" (built automatically, don't edit by hand)
meta/<id>.json        Information about a theme
themes/<id>.detheme   the theme
previews/<id>.png     preview image
tools/                Validation (detheme.py) and list (index.py)
server/               Accepting submissions and validation dashboard, see server/README.md
```

Format of the list: [docs/formats/store.md](https://github.com/VeridonNetzwerk/display-engine/blob/main/docs/formats/store.md)
in the Display Engine repository.

## Licenses

All themes are under the same license: **CC BY 4.0**
([in plain words](https://creativecommons.org/licenses/by/4.0/deed.de)). Anyone may use, modify and
pass on a theme free of charge, as long as the author is credited. One license for everyone, so that
nobody has to compare licenses.

Converted themes (e.g. from TURZX) additionally carry `ported_from` (source format) and
`original_author` (original author) in `meta/<id>.json` and `index.json`. When submitting, one confirms
that one made the original oneself or that its author permits sharing it.
Forks (own versions of a theme from "Discover") carry `fork_of` (`id`, `title`, `author`
of the source); the server takes title and author from "Discover", not from the theme. The tools in `tools/` and `server/` are under GPL-3.0-or-later.


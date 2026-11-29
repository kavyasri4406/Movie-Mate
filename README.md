# MovieMate
A movie and TV tracker, made the same way as Book Shelf: a **Future watch** list, **Watching**,
**Watched** with star ratings and reviews (re-watches keep their own date, rating and review),
a **Liked** list, your own lists, notes, a watch calendar with week streaks, stats (films and hours
watched, a yearly goal, top genres, directors and actors) and a year wrap. Accounts keep your
movies on the server, and a share link shows your movies and reviews to friends.

It is one folder: `index.html` (the whole app), `assets/icons/`, `sw.js` and `manifest.webmanifest`
(install on a phone), and `server.py`, a small Python server with no dependencies.

## Run it on your computer

```bash
python3 server.py
```

Then open http://localhost:8766/index.html.

## Movie search

Search uses **Cinemeta**, a free movie database built on IMDb data. It needs no key and returns
posters, year, director, cast, runtime, genres and the plot, for movies and TV shows. It copes with
small spelling mistakes and also takes a pasted IMDb link. The browser asks Cinemeta directly; if
that fails, `server.py` passes the request on (`/api/cine`). If a film is missing, add it by hand.

## Trailers, where to watch, similar movies

- **Play trailer** on a movie's page plays its YouTube trailer (Cinemeta gives the video id).
- **Watch it** has buttons that search JustWatch (which shows the app that has it in India), Netflix,
  Prime Video, JioHotstar and YouTube for the title.
- **More like this** on a movie's page, and **Picked for you** on Home (from movies you liked or
  rated 4★ and up), come from Cinemeta: films by the same director and lead actors, then the same genre.

## Actors, directors and share cards

- Tap a director or actor on a movie's page to see their films. The list comes from **Wikidata**
  (free, no key), starting from the movie you came from so the right person is found; the movie
  search is a backup.
- **Share as image** (under a review) and **Share my wrap** (Stats → Year wrap) draw a 1080×1920
  picture for a WhatsApp status or Instagram story. Posters come through `server.py`
  (`/api/img`, which only fetches from images.metahub.space) so the picture can include them.

## Collections, filters and feelings

- **Movies → Collections** groups film series and sequels (Baahubali, K.G.F, Enola Holmes…), with
  "1 of 3 watched" and the parts you haven't added yet. A movie's page shows its collection too.
- **Language, Year and Length** filters in the Movies tab. A movie's language is the film's own
  language (from Wikidata) plus any "Watched in" language you picked.
- **Reviews** has feeling buttons (😂 Funny, 🥲 Emotional, 🔥 Mass, 🤯 Mind-blowing, 😴 Boring…) that
  find reviews using those words and highlight them.

## Deploy (free): Vercel + Neon

1. On vercel.com choose **Add New → Project** and import this GitHub repository.
   Framework preset: **Other**. Leave the build command empty.
2. Under **Environment Variables** add `DATABASE_URL` (a Neon connection string) and `TRUST_PROXY=1`.
3. Deploy.

Vercel serves `index.html`, `sw.js` and the icons as plain files. Every `/api/...` request goes to
`api/index.py` (see `vercel.json`), which runs the same code as `server.py`. Vercel keeps no files
between requests, so `DATABASE_URL` is required for accounts.

## Deploy (free): Render + Neon

1. Put this folder in a GitHub repository. `data/` and `.env*` are in `.gitignore`.
2. On Render, create a **Web Service** from the repository (Docker, Free instance), or use
   **New → Blueprint**, which reads `render.yaml`.
3. Add the environment variables `DATABASE_URL` (a Neon connection string) and `TRUST_PROXY=1`.

The tables are named `m_users`, `m_sessions`, `m_libraries` and `m_shares`, so MovieMate can use
the same Neon database as Book Shelf without touching its tables.

| Setting | What it does |
|---|---|
| `PORT` | Port to listen on. Most hosts set this for you. Default 8766. |
| `DATABASE_URL` | A Neon Postgres connection string. Accounts then survive restarts. |
| `DATA_DIR` | Folder for `movieshelf.db` when `DATABASE_URL` is not set. Default `./data`. |
| `TRUST_PROXY=1` | Set when running behind the host's HTTPS proxy. |

Without `DATABASE_URL`, accounts live in SQLite on the host's disk, and a free host wipes them on
every restart. Installing on a phone and offline use need `https://`.

## Notes

- There is no password reset: accounts have no email step.
- Profile → Download a backup saves everything as a JSON file; Restore brings it back.

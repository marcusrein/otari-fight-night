# For organizers

Scores are self-reported and the machines differ, so trust comes from process, not from the card:

- **Fix the scored config** in the announcement: `PRESET=medium`, `ROWS=50`, the stock team as
  it is on `main`. If you change the stock team or its prompts after the announcement, say so;
  a match to an official snapshot does not replace the announced-stock eligibility requirement.
- **The rerun, step by step.** When submissions close: pick the scoring seed by rolling it in
  front of a witness and write it down. Verify every submission as described below; shortlist the
  five eligible entries with the highest self-reported delta. For each, copy `team.yml` and its
  prompts from the recorded submission commit over a clean official checkout with the announced
  stock. Run `SEED=<the seed> make fight`. About five minutes per entry on a
  16 GB machine. Rank by the rerun's delta. The self-reported card is evidence for the other
  rubric lines, not the score.
- **Never publish the scoring seed.** The generator is deterministic and public, so a seed is an
  answer key: anyone with it can run `make gen` and paste the golden file into a prompt. Pick it
  when submissions close, rerun every contender yourself from your own clone and your own `.env`,
  and keep it. Cards are markdown and can be edited by hand; the rerun is the check.
- **Verify before shortlisting.** `make check-card CARD=their-fight-card.json` is an optional
  screen, not an eligibility gate; a clean template or CRLF checkout can fail it.
  From a full organizer checkout with `marcusrein/otari-fight-night` as `origin`, run
  `uv run check_submission.py CARD REPO FULL_COMMIT` with the original JSON, a separate local
  clone of the submitted repo, and the timely submission's full SHA. For repo-only links, use
  the default-branch tip recorded at the deadline. The verifier matches committed protected
  paths against one official `main` snapshot from launch onward. It accepts as-committed
  fingerprints or fingerprints with uniform LF or CRLF line endings. Exit `0` passes the
  evidence check only; confirm the announced stock and other eligibility requirements
  separately. Exit `1` reports discrepancies; if a hash mismatch comes with evidence of a
  clean checkout with mixed line endings, send that evidence to the Jam owner. Also refer
  exit `3` (missing evidence) or `4` (discrepancies plus missing evidence) to the Jam owner.
  Do not guess the SHA or fail an entry for unavailable evidence alone.
- **Measure the noise first.** Run `TEAM=teams/stock.yml make fight` a few times and publish the
  stock-vs-stock spread. Only deltas outside that band mean anything. On the reference machine
  the stock team scored 42.0 and 40.9 on the same seed in two runs, so expect a point or two.
- **Models must be plain public Ollama tags.** No `-cloud` tags (they leave the machine through
  Ollama and still show as local), no custom Modelfiles (not reproducible). A team has to fit
  in 16 GB.
- **Local only for Jam Sesh #1.** A card with "requests served locally" below 100% is not
  eligible.

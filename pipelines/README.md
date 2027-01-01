# Scheduled data pipelines

GitHub Actions refreshes five dashboard columns and publishes through
`scripts/auto_publish.py`. Policy is excluded. Mutual funds, private funds,
earnings, feed, feed analysis, and ETF tracker files are not updated here.

## Schedules (UTC)

| Workflow | Cron | Beijing time |
|---|---|---|
| `refresh-bottom.yml` noon | `20 4 * * 1-5` | weekdays 12:20 |
| `refresh-bottom.yml` close | `40 7 * * 1-5` | weekdays 15:40 |
| `refresh-emotion.yml` midday | `30 4 * * 1-5` | weekdays 12:30 |
| `refresh-emotion.yml` close | `43 7 * * 1-5` | weekdays 15:43 |
| `refresh-etf-momentum.yml` | `10 8 * * 1-5` | weekdays 16:10 |
| `refresh-openrouter.yml` | `40 0 * * *` | daily 08:40 |
| `refresh-gpu.yml` | `43 0 * * *` | daily 08:43 |

Each workflow uses its own fetch concurrency group with `cancel-in-progress: false`.
Publish jobs share `dashboard-publish-main` with `cancel-in-progress: false`, so
concurrent fetches can run together and only the git publish step is serialized.

Fetch jobs record SHA-256 digests of the refreshed files. Publish jobs download
each artifact into its repo-relative directory (`data`, `sentiment/data`,
`momentum/data`, or `openrouter/data`) and refuse to run `auto_publish.py` unless
those files match the fetch hashes. This keeps `actions/upload-artifact@v4` from
silently dropping parent directories.

On a weekend or holiday, `refresh-bottom.yml` exits 0 when the latest trading day
is already published, matching the emotion pipeline. PCR history is stamped with
the latest trading date (`as_of`), never a later calendar day.

## Secrets

Configure these in GitHub Actions repository secrets:

- `OPENROUTER_API_KEY` — required for the OpenRouter workflow. If missing, the job logs a skip and leaves `openrouter/data/openrouter.json` unchanged.
- `SILICONDATA_TOKEN` — required for the GPU workflow. If missing, the job logs a skip and leaves the same JSON unchanged.
- `TUSHARE_TOKEN` — optional for bottom, emotion, and ETF momentum. Scripts fall back to public endpoints when it is unset.
- `TUSHARE_HTTP_URL` — optional Tushare mirror URL.

Never commit `.env`, key files, or tokens.

## Safe manual test

1. Open Actions → the workflow → Run workflow.
2. Leave `dry_run` enabled (the default).
3. Confirm the publisher guards pass and that `main` is unchanged.
4. After secrets are set, run again with `dry_run` off only when you intend to publish.

A real publish fast-forwards `main` and then calls `deploy-pages.yml`, because a
`GITHUB_TOKEN` push does not start the Pages `on: push` workflow.

# sky-radar

**A read-only GPS sky radar for the Linux terminal, drawn from gpsd.**

![sky-radar demo sky plot](screenshots/sky-radar-demo.png)

*Snapshot from `--demo`: a synthetic sky, not a real receiver.*

sky-radar listens to gpsd's JSON socket (`127.0.0.1:2947`) and draws a radar scope of every satellite the receiver can see. It works with any GNSS receiver that gpsd supports.

## Features

- **Polar scope:** centre = zenith, rim = horizon, north up, with a sweeping beam. Faint trails show how each satellite drifts while it runs.
- **Signal bars:** per-satellite C/N0 in dB-Hz, plus an ASCII sparkline history.
- **GPS clock:** GPS UTC, local time, and the system-minus-GPS offset. The offset is only displayed.
- **Constellation colours:** G = GPS (green), R = GLONASS (magenta), E = Galileo (blue), S = SBAS (yellow), Q = QZSS (cyan). `[brackets]` mark satellites used in the fix.
- **Demo mode:** `--demo` feeds a synthetic sky, so it runs with no gpsd and no receiver, and its snapshots are safe to share.
- **SVG snapshots:** `--snapshot` writes a sky plot with labels placed so they do not overlap.

## Requirements

- Linux
- Python 3, standard library only (including `curses`)
- gpsd, running locally, with a GNSS receiver attached (not needed for `--demo`)

## Run it

```bash
./run.sh                              # live terminal scope, q to quit
./run.sh --once                       # 4 s text report
./run.sh --snapshot sky.svg           # 20 s listen, writes an SVG sky plot
./run.sh --demo                       # synthetic sky, no gpsd or receiver needed
./run.sh --demo --snapshot demo.svg   # snapshot of the synthetic sky
```

`--seconds N` sets the listen time for `--once` and `--snapshot`.

## Options

```
--once                 print a text report and exit
--snapshot FILE.svg    write an SVG sky plot and exit
--seconds N            listen time for --once/--snapshot (default 4 / 20)
--demo                 synthetic sky; no gpsd or receiver needed
-h, --help             show help
```

## Notes

- **Read-only:** it only sends gpsd the normal `?WATCH` subscribe. It never reconfigures the receiver or gpsd, and never sets the system clock.
- **Privacy:** latitude, longitude and altitude from TPV reports are ignored on purpose, and nothing coordinate-based is shown, printed or written into snapshots. That is not the whole story, though: the positions of real satellites in the sky, paired with the time, depend on where the receiver is. A shared snapshot of a *real* sky with its timestamp can therefore reveal an approximate location. Share `--demo` snapshots instead.
- gpsd interleaves DOP-only SKY reports with empty satellite lists; those are skipped so the scope doesn't flicker.
- If gpsd is down it shows "gpsd unreachable" and retries every 3 s. If the receiver is unplugged or has no fix, the status line says so.
- The system-GPS offset is rough (about 1 s), since gpsd TPV timestamps arrive a bit after the second. It's a toy, not a PPS discipline.

## Files

- `skyradar.py`: the whole toy, commented
- `run.sh`: launcher
- `screenshots/`: demo preview

## License

MIT License. Copyright (c) 2026 odgerz. See [LICENSE](LICENSE).

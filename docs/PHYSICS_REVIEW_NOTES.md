# Physics review notes (2026-11-30)

This file records review limitations separately from the glossary served to MCP clients.
The glossary itself should not carry "I could not verify this" meta-comments.

## Verified / corrected

- `U = V²/(ω·R/Q) = 8.05 J` at 1.5 MV, `Pc = V²/(R/Q·Q0) = 25.3 W` at Q0=1e9.
- `R/Q = 89 Ω` uses the accelerator definition `R = V²/Pc`; the circuit definition
  `R = V²/(2Pc)` would give 44.5 Ω.
- Natural amplitude tau 95–108 µs; energy tau is half.
- Beam-loaded amplitude tau: 300 mA ≈57.0 µs, 400 mA ≈49.7 µs (energy half).
- `Pbeam` is per cavity: 124.2/165.6 kW at 300/400 mA; `cosφ=1.242/4.5≈0.276`.
- betatron tune: measured `f_β` gives the fractional tune; the integer part needs a lattice model.
- PSI = Personnel Safety Interlock; MPS = Magnet Power Supply in this dataset.

## Not fully verified

- Design requirement ΔE/E > 2.7% (the extracted text was not usable). The glossary
  therefore states only the 2.8% RF acceptance at 4.5 MV.
- Textbook chapter/section locators for the 32 references.
- The over-input 1.2× setting is internal; it is a power ratio (voltage amplitude 1.095×).
- 313-event class/delay statistics are code-computed from the feature store, not a
  literature value.
- Interlock operation details and the current deployment status of the Fast Interlock
  System need checking against the original papers/logs.
- TTC 2022 lists both 1.4 MV/unit and 1.5 MV Vacc/cavity; the definition difference
  was not established, so it is not used to claim a time-period difference.
- Not all 32 references were individually verified.

## Timing definitions

- `rf_single_station`: cavity 50% → beam 50%; postmortem 21 events, median 298 µs,
  range 275–333 µs (beam-first 2 events excluded).
- MIS: cavity 50% → beam 50%; 157 events, median 294 µs, range 158–346 µs.
- PSI: 2 events, median 295.1 µs, range 292–298.2 µs; small sample.
- MECHVAC: described as MIS-like, but the 56 cm_vacuum feature-store events include
  beam-first cases and do not show the same 300 µs distribution.
- The simple energy-loss model (106–114 µs) uses a different definition and is not
  the measured cavity50→beam50 time.

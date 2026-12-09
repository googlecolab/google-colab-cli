# Backlog

Deferred follow-ups that are understood but intentionally not part of the
current change.

## Windows/WSL integration (PR #2)

Source: CodeRabbit review on `6128226`, 2026-12-09. Both findings are minor.

- **Provide a recovery step that survives partial Windows removal.**
  If `colab.cmd` is locked, uninstall can remove `colab.ps1` and
  `ColabWin.psm1` before it reports the failure, after the PATH entry is
  already gone. The remaining launcher then cannot run the uninstaller again.
  Either print explicit instructions to unlock and delete the reported residual
  files, or keep a usable cleanup entry point until removal succeeds.
  (`windows/ColabWin.psm1`, uninstall failure path.)

- **Use a retained launcher for multi-distribution cleanup.**
  Every successful `colab --windows uninstall` removes the Windows launcher,
  helper, saved selection, and PATH entry, not only the final run. The README
  and design doc currently tell users to select and uninstall each distribution
  with the installed launcher, which stops working after the first cleanup.
  Document calling a retained checkout's `windows\colab.ps1` for each
  distribution instead.
  (`windows/README.md`, `docs/08_windows_wsl.md`.)

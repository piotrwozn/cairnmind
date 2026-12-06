# Accessibility

Cairnmind is a local-first engineering memory engine for software developers and coding agents. Anyone working on software — whether navigating strictly by keyboard, working in a zoomed-in narrow terminal, relying on plain-text output with a screen reader, turning off interface animations, or switching between English and Polish — should be able to inspect project memory, verify evidence, and contribute to the project.

This document describes Cairnmind's accessibility priorities, expectations for contributors, how to report a barrier, which environments are currently tested, and known limitations alongside plain-text workarounds.

## Priorities

Cairnmind has not undergone a formal accessibility evaluation and makes no verified WCAG conformance claim. We use WCAG 2.2 Level AA principles as an aspirational guide while preparing the `1.0` release, focusing on practical outcomes across our surfaces:

- **Plain-text and line-oriented parity:** Core inspection, search, pre-flight drift checks, impact analysis, and cited Q&A work as standard line-oriented CLI commands (with optional `--json` output) so users are not forced into a full-screen TUI or browser UI to read project state.
- **Keyboard-first navigation and input safety:** Every workflow in the terminal workspace operates by keyboard alone. Routine confirmations focus **Cancel** by default so an accidental `Enter` does not approve an action, `Esc` closes dialogs at any moment, and consent dialogs ignore buffered keystrokes typed before the dialog appeared (plus a `0.4 s` initial approval hold).
- **Usability at high zoom and narrow viewports (`80x24`):** The default **Focus** layout displays one view across the full terminal width rather than cramped multi-pane columns, and controls, menus, and forms are designed to stay reachable in an `80x24` terminal when font sizes are enlarged.
- **Meaning beyond color and motion:** Statuses, session states, and evidence states always include explicit words alongside colors (`terminal_theme.py`), evidence state is never indicated by green alone, and animations can be disabled via **More → Settings → Reduce motion**.
- **Clear language and bilingual UI:** CLI errors print a single plain sentence naming the problem and the next step instead of full usage dumps, and workspace panels support live switching between **English** and **Polski** without a restart.

## Contributor expectations

Pull requests that add or change CLI output (`src/cairnmind/cli_cmds/`), terminal workspace views (`src/cairnmind/terminal/`), the local web cockpit (`src/cairnmind/ui/` and `ui/`), or documentation should uphold these guardrails:

- **Never rely on color alone:** Pair every new badge, border highlight, or diff indicator with a clear text label in both English and Polish.
- **Check narrow-terminal (`80x24`) behavior:** Ensure dialogs, buttons, and translated labels wrap or scroll cleanly without hiding action buttons or silently clipping meaning.
- **Preserve keyboard focus and safe defaults:** Keep `Tab`, arrow-key, and `Esc` navigation predictable; keep routine confirmations focused on **Cancel**; and use the shared consent dialog guards for actions requiring explicit user approval.
- **Keep plain-text and `--json` paths working:** When adding visual inspection features to the workspace or web cockpit, preserve or document an equivalent CLI read path where practical, and escape untrusted control sequences in terminal output.
- **Run existing automated checks:** Run `pytest` (including CLI wrapping and workspace tests), `ui/` Vitest (`jsdom`) unit tests for web cockpit changes, Ruff, Pyright, and documentation link checks. In your pull request description, briefly note how keyboard navigation, `80x24` layout fit, or CLI output was verified.

## Reporting accessibility issues

If you run into a barrier while using Cairnmind or reading its documentation, please report it in whichever way is easiest for you:

- **GitHub Issues:** Open an issue at <https://github.com/piotrwozn/cairnmind/issues/new> (add the `accessibility` label if available).
- **Email fallback:** If GitHub's issue form itself gets in the way, email `piotrwozn@gmail.com` with `Cairnmind accessibility` in the subject line.

Helpful context to include when applicable:

- What task you were trying to complete (for example, confirming a plan, reading citations, or running `cairnmind brief`).
- Which surface or URL was involved (CLI command, terminal workspace, `cairnmind ui`, or documentation page).
- What happened versus what you expected.
- Your operating system, terminal emulator (or browser), and any assistive technology, zoom level, or display settings involved.

Screenshots and terminal recordings are completely optional, and you never need to disclose personal medical or disability information.

### Severity

Maintainers assign or confirm severity during triage — you do not need to pick a level when reporting:

- **Critical:** Blocks completing a core task with no plain-text or keyboard workaround — for example, being unable to confirm a plan or review a record with assistive technology because the action requires the terminal workspace, or a dialog trapping keyboard focus.
- **High:** Makes a task difficult to complete, hides verification or safety warnings, or requires a complex workaround — for example, an action button cut off in an `80x24` zoomed terminal or a state communicated only through color.
- **Medium / Low:** Causes extra keystrokes, noisy screen redraws where a simple CLI command already exists, or minor wording and layout friction that does not block completing the task.

### How we respond

Cairnmind is maintained as an independent open-source project, so we commit to timelines we can keep consistently:

- **Acknowledgement:** New accessibility issues are typically reviewed and acknowledged within **7 days**.
- **Immediate workarounds:** When an existing CLI command, flag, or configuration option unblocks your task right away, we will share it in our first reply.
- **Progress and verification:** Status updates are posted directly on the issue as fixes land. Once a fix is available, we invite (but never require) the reporter to confirm whether it resolves the barrier in their environment.

## Ownership and maintenance

Accessibility is maintained by **Piotr Woźnicki (`@piotrwozn`)**, creator and maintainer of Cairnmind. Responsibilities include triaging accessibility reports, checking user-facing pull requests against the guardrails above, and keeping this document accurate.

This statement is reviewed ahead of major release milestones (including the `1.0.0` stability freeze) and whenever workspace or web UI surfaces change substantially. If maintainership expands or transfers in the future, accessibility ownership will transfer alongside core repository maintainership and be updated here and in `CONTRIBUTING.md`.

## Supported environments

What is currently tested:

- **Operating systems (CI-tested):** Linux, macOS on Apple silicon, and Windows 10/11.
- **CLI and MCP server:** Tested with keyboard input, non-interactive pipes, and `--json` output in standard POSIX shells and Windows PowerShell / Windows Terminal.
- **Terminal workspace (`cairnmind` / `cairnmind tui`):** Tested with keyboard-only input, 256-color terminal palettes, `80x24` and wide layouts, English and Polish locales, `tmux 3.4+` + Textual on Linux/macOS, and the standalone Textual workspace on Windows.
- **Local web cockpit (`cairnmind ui`, preview):** Tested functionally in desktop Chromium, Firefox, and Safari browsers and with Vitest (`jsdom`).

What has **not** yet been formally evaluated:

- Screen readers (such as VoiceOver, NVDA, JAWS, or Orca), braille displays, voice-control tools, and OS-level screen magnifiers across the TUI and web cockpit.

## Known limitations

- **Full-screen terminal workspace redraws with screen readers:** The multi-pane terminal workspace (`tmux` + Textual) updates panes, borders, and status rows dynamically, which can produce repetitive or out-of-order speech in terminal screen readers.
  - *Workaround:* Use Cairnmind's line-oriented CLI commands (`cairnmind brief`, `cairnmind ask`, `cairnmind pulse`, `cairnmind scan --diff`, `cairnmind impact`, `cairnmind records`, `cairnmind memory show`, `cairnmind status`, `cairnmind doctor`), with plain text or `--json`. None of them require `tmux`.
- **Confirming or replacing records requires the open terminal workspace:** To prevent coding agents or scripts from forging human approval, actions that record a person's authority — confirming, disputing, or replacing a record, confirming a plan, releasing a record past the secrets gate, importing team memory over local verdicts, and deleting project memory — require the key held by the open terminal workspace (`person_key`). They cannot be run from plain CLI pipes or the web cockpit. If the terminal workspace blocks you from completing these actions with assistive technology, please open an issue so we can prioritize an accessible confirmation path.
- **Visual memory and blast-radius graphs:** Both the 3D ASCII graph in the terminal workspace and the 4-column dependency/blast-radius graph in `cairnmind ui` are visual layouts without structured screen-reader graph navigation.
  - *Equivalent access:* Use `cairnmind impact`, `cairnmind records`, and `cairnmind memory show --sources` to inspect the same links, citations, and change impact as plain text or JSON.
- **Experimental web cockpit (`cairnmind ui`) and silent video demos:** The preview browser cockpit has not yet been audited for full ARIA semantics, focus management, or high-contrast themes, and short product demo videos rely on on-screen terminal/UI captions without spoken audio descriptions.
  - *Equivalent access:* Run `uvx cairnmind try` in your terminal to step through the demo workflow directly as text, and use the CLI commands above in place of `cairnmind ui`.

## Feedback and improvements

Suggestions for improving this statement, our contributor checks, or documentation clarity are welcome via [GitHub Issues](https://github.com/piotrwozn/cairnmind/issues) or pull requests. If you have encountered an active barrier while using Cairnmind, please follow [Reporting accessibility issues](#reporting-accessibility-issues) above so we can prioritize a fix and share a workaround right away.

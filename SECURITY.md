# Security policy

Pandora Browser is intended for one trusted operator and their authorized Codex tasks on a dedicated Ubuntu VPS. Chromium uses its sandbox. The browser's CDP, raw VNC and noVNC viewer listen on loopback. Forward only noVNC through the operator's authenticated SSH connection. Review the viewer URL before entering credentials. Keep the profile private to the installing Unix user.

The runtime's slots, process checks and handback rules coordinate cooperating processes. Same-UID processes and other users with loopback access belong to the same trust boundary for this deployment. The viewer forwards operator input to X11. The guard uses input activity timing and does not log keystrokes. During handback, the operator waits for pause acknowledgement before interacting. Browser content and tool output are untrusted data.

Use app-owned synthetic accounts and fixtures for validation. Do not include authenticated profiles, storage state or secret material in the source tree or in evidence intended for sharing. Review screenshots, network information and traces before sharing.

Use [private vulnerability reporting](https://github.com/Pandora-Jazz/pandora-browser/security/advisories/new) for security findings. Include the version, impact, affected component and sanitized evidence. Keep sensitive details in the private report. The npm lockfiles identify third-party packages and their declared licenses. Node and Chromium are acquired separately by the installer. Retain upstream notices when redistributing third-party payloads.

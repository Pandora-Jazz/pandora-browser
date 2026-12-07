# Contributing

Use an ordinary Linux account and a synthetic app or an application you are authorized to test. Keep credentials, authenticated profiles and private browser evidence out of Git. Use [private vulnerability reporting](SECURITY.md) for security findings.

Run the contract tests before submitting a change.

```bash
python3 -B -m unittest discover -s tests
```

For installer, transport or browser lifecycle changes, also run the relevant [browser acceptance checks](examples/fixture/README.md). Include the Ubuntu and Codex versions, the behavior you tested and any unverified paths in the pull request.

# Security policy

## Reporting a vulnerability

Please report security problems **privately** through GitHub:
[Report a vulnerability](https://github.com/esikora/gps-plate-reader/security/advisories/new) (tab "Security" → "Report a
vulnerability"). Don't open a public issue for them.

Include what is affected (command, file, commit), how to reproduce it and what an attacker
could do. This is a personal project maintained in spare time: reports are read and answered
on a best-effort basis, without a fixed response time.

## Supported versions

Only the latest commit on `main` is supported; there are no releases yet.

## Scope

- The code in this repository: the command-line tools, the parser and the review page
  (`gps-plate-reader`, a local HTTP server bound to 127.0.0.1).
- Not in scope: problems in Ollama, the model or the libraries the project uses; please
  report those to their projects. Running the review page on a public network interface is
  not supported.

The project runs locally and sends no photos or data anywhere except the downloads it is
asked to make (photos from the log links, place data, map tiles).

# Contributing

Thanks for your interest. gps-plate-reader is a personal project maintained in spare time.

## Issues are welcome

- **Bug reports:** something fails, crashes or reads a coordinate wrong.
  [Open a bug report](https://github.com/esikora/gps-plate-reader/issues/new?template=bug_report.yml).
- **Ideas:** a plate format the parser doesn't know, a check, a feature.
  [Suggest an idea](https://github.com/esikora/gps-plate-reader/issues/new?template=idea.yml).
- **Security problems:** privately, see [SECURITY.md](SECURITY.md).

Issues are answered on a best-effort basis, without a fixed response time.

## Pull requests only after agreement in an issue

Please don't send unsolicited pull requests. Open an issue first and describe the change;
if we agree on it there, a pull request is welcome. Pull requests without such an issue may
be closed without review.

For an agreed change:
- Follow the setup and the rules for changes in [README-DEV.md](README-DEV.md#development)
  (e.g. a test case for every parser change, `PROMPT_VERSION` for prompt changes).
- Run `uv run pytest`; the CI runs the same tests on Ubuntu and Windows.
- Keep the change focused; update the documentation it touches.
- Your contribution is licensed under the [MIT License](LICENSE) of the project.

## Privacy: no photos or logs of other geocachers

The photos and logs of the cache belong to the geocachers who posted them. Please don't
attach them, their names or links to them to issues or pull requests. Instead:
- type the text printed on the plate (that is what the parser needs), or
- use a photo you took yourself, or describe the problem without a photo.

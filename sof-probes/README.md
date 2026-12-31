<!-- SPDX-License-Identifier: BSD-3-Clause -->
# sof-probes

Splits a SOF probes extraction stream into one file per buffer:
`buffer_<id>.wav` for audio, `buffer_<id>.bin` for anything else.

It is a host tool with no dependencies besides stock Rust:

```bash
cargo build --release
cargo test
```

`make` at the top level builds it too, and skips it when `cargo` is missing.

Parse a capture, with a JSON summary on standard output:

```bash
sof-probes -p capture.bin -j
```

Parse a live capture. The WAV headers are kept up to date, so the files
are valid even if the tool is killed:

```bash
crecord -c <card> -d <device> <options> | sof-probes
```

Print firmware logs sent through probes with `-l`.

### Android devices, over ADB

Parse a capture made on the device:

```bash
adb pull /data/local/tmp/capture.bin
sof-probes -p capture.bin
```

Parse a live capture, without a file on the device. Use `exec-out`, which
does not change the binary data, and drop the messages of the recorder, which
ADB would mix with it:

```bash
adb exec-out "crecord -c <card> -d <device> <options> 2>/dev/null" | sof-probes
```

## Differences from `tools/probes` in the SOF repository

The options `-p`, `-l` and `-h` and the output files are the same, except:

* the last packet of a capture is not lost;
* after a damaged packet, the search resumes right after its sync word;
* float samples are marked as float in the WAV header;
* there is no limit of 32 buffers;
* an unknown sample rate is reported (48000 Hz is still written);
* the exit status is not 0 on failure, or when no packet was found.

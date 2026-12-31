// SPDX-License-Identifier: BSD-3-Clause
//! Splits a SOF probes extraction stream into one file per buffer.

use sof_probes::{Format, Packet, Parser};
use std::collections::{btree_map::Entry, BTreeMap};
use std::fs::File;
use std::io::{self, BufWriter, Read, Write};
use std::os::unix::fs::FileExt;
use std::process::ExitCode;

const USAGE: &str = "\
Usage: sof-probes [-p FILE] [-l | -j]

Writes buffer_<id>.wav for audio and buffer_<id>.bin for anything else.

  -p FILE  parse FILE instead of standard input
  -l       write what is not audio (firmware logs) to standard output
  -j       print a JSON summary to standard output
  -h       show this help

Exit status: 0 done, 1 failed or no packet found, 2 wrong usage.";

const WAV_HEADER: u64 = 44;

struct Output {
    path: String,
    /// `None` means standard output.
    file: Option<BufWriter<File>>,
    format: Format,
    packets: u64,
    bytes: u64,
    format_changed: bool,
}

impl Output {
    fn create(id: u32, format: Format, log: bool) -> io::Result<Self> {
        let audio = format.is_audio();
        let path = format!("buffer_{id}.{}", if audio { "wav" } else { "bin" });
        let file = if log && !audio {
            None
        } else {
            eprintln!("sof-probes: creating {path}");
            let mut file = File::create(&path)
                .map_err(|e| io::Error::new(e.kind(), format!("{path}: {e}")))?;
            if audio {
                if format.rate().is_none() {
                    eprintln!("sof-probes: {path}: unknown sample rate, using 48000 Hz");
                }
                file.write_all(&wav_header(format))?;
            }
            Some(BufWriter::new(file))
        };
        Ok(Self {
            path,
            file,
            format,
            packets: 0,
            bytes: 0,
            format_changed: false,
        })
    }

    fn write(&mut self, packet: &Packet) -> io::Result<()> {
        if packet.format != self.format && !self.format_changed {
            self.format_changed = true;
            eprintln!(
                "sof-probes: {}: the format changed, keeping the first",
                self.path
            );
        }
        match &mut self.file {
            Some(file) => file.write_all(packet.data)?,
            None => io::stdout().write_all(packet.data)?,
        }
        self.packets += 1;
        self.bytes += packet.data.len() as u64;
        Ok(())
    }

    /// Writes out the data and its size, so that the file is valid even if we
    /// are killed.
    fn flush(&mut self) -> io::Result<()> {
        let Some(file) = &mut self.file else {
            return io::stdout().flush();
        };
        file.flush()?;
        if !self.format.is_audio() {
            return Ok(());
        }
        let file = file.get_ref();
        let size = |n: u64| u32::try_from(n).unwrap_or(u32::MAX).to_le_bytes();
        file.write_all_at(&size(self.bytes + WAV_HEADER - 8), 4)?;
        file.write_all_at(&size(self.bytes), WAV_HEADER - 4)
    }

    fn json(&self, id: u32) -> String {
        let f = self.format;
        let audio = if f.is_audio() {
            format!(
                r#","rate":{},"channels":{},"valid_bits":{},"container_bits":{},"float":{}"#,
                f.rate().map_or("null".into(), |r| r.to_string()),
                f.channels(),
                f.valid_bits(),
                f.container_bits(),
                f.is_float()
            )
        } else {
            String::new()
        };
        format!(
            r#"{{"buffer_id":{id},"file":"{}","packets":{},"bytes":{}{audio}}}"#,
            self.path, self.packets, self.bytes
        )
    }
}

fn wav_header(f: Format) -> Vec<u8> {
    let rate = f.rate().unwrap_or(48000);
    let block = f.channels() * (f.container_bits() / 8);
    let mut h = b"RIFF\0\0\0\0WAVEfmt \x10\0\0\0".to_vec();
    h.extend(if f.is_float() { 3u16 } else { 1 }.to_le_bytes());
    h.extend(f.channels().to_le_bytes());
    h.extend(rate.to_le_bytes());
    h.extend((rate * u32::from(block)).to_le_bytes());
    h.extend(block.to_le_bytes());
    h.extend(f.container_bits().to_le_bytes());
    h.extend(b"data\0\0\0\0");
    h
}

/// Returns whether any packet was found.
fn run(mut input: impl Read, log: bool, json: bool) -> io::Result<bool> {
    let mut parser = Parser::default();
    let mut outputs = BTreeMap::<u32, Output>::new();
    let mut chunk = vec![0; 64 << 10];
    loop {
        let len = match input.read(&mut chunk) {
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            r => r?,
        };
        parser.feed(&chunk[..len]);
        while let Some(packet) = parser.next_packet(len == 0) {
            let output = match outputs.entry(packet.buffer_id) {
                Entry::Occupied(e) => e.into_mut(),
                Entry::Vacant(e) => e.insert(Output::create(packet.buffer_id, packet.format, log)?),
            };
            output.write(&packet)?;
        }
        outputs.values_mut().try_for_each(Output::flush)?;
        if len == 0 {
            break;
        }
    }

    if parser.corrupt > 0 {
        eprintln!("sof-probes: skipped {} damaged packets", parser.corrupt);
    }
    if parser.truncated {
        eprintln!("sof-probes: the stream ends in the middle of a packet");
    }
    if outputs.is_empty() {
        eprintln!("sof-probes: no probe packet found");
    }
    if json {
        let buffers: Vec<_> = outputs.iter().map(|(id, o)| o.json(*id)).collect();
        writeln!(
            io::stdout(),
            r#"{{"buffers":[{}],"corrupt_packets":{},"truncated":{}}}"#,
            buffers.join(","),
            parser.corrupt,
            parser.truncated
        )?;
    }
    Ok(!outputs.is_empty())
}

fn main() -> ExitCode {
    let (mut path, mut log, mut json) = (None, false, false);
    let mut args = std::env::args_os().skip(1);
    while let Some(arg) = args.next() {
        match arg.to_str() {
            Some("-p") => path = args.next(),
            Some("-l") => log = true,
            Some("-j") => json = true,
            Some("-h") => {
                println!("{USAGE}");
                return ExitCode::SUCCESS;
            }
            _ => return usage_error(),
        }
        if arg == "-p" && path.is_none() {
            return usage_error();
        }
    }
    if log && json {
        return usage_error();
    }

    let result = match &path {
        Some(p) => File::open(p)
            .map_err(|e| io::Error::new(e.kind(), format!("{}: {e}", p.to_string_lossy())))
            .and_then(|f| run(f, log, json)),
        None => run(io::stdin().lock(), log, json),
    };
    match result {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => ExitCode::FAILURE,
        Err(e) => {
            eprintln!("sof-probes: {e}");
            ExitCode::FAILURE
        }
    }
}

fn usage_error() -> ExitCode {
    eprintln!("{USAGE}");
    ExitCode::from(2)
}

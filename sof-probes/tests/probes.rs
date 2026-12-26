// SPDX-License-Identifier: BSD-3-Clause
use sof_probes::{Format, Parser};
use std::{fs, path::PathBuf, process::Command};

/// 48 kHz, 2 channels, 32 bits.
const S32: u32 = 1 << 31 | 8 << 19 | 1 << 14 | 3 << 12 | 3 << 10;

fn packet(id: u32, format: u32, data: &[u8]) -> Vec<u8> {
    let words = [0xBABE_BEBA, id, format, 5, 1, data.len() as u32];
    let sum = words.iter().fold(0u32, |a, w| a.wrapping_add(*w));
    let mut p: Vec<u8> = words.iter().flat_map(|w| w.to_le_bytes()).collect();
    p.extend(data);
    p.extend(u64::from(sum).to_le_bytes());
    p
}

/// The (id, first byte) of each packet, fed `step` bytes at a time.
fn parse(stream: &[u8], step: usize) -> (Vec<(u32, u8)>, u64, bool) {
    let mut parser = Parser::default();
    let mut found = vec![];
    for (chunk, eof) in stream
        .chunks(step)
        .map(|c| (c, false))
        .chain([(&[][..], true)])
    {
        parser.feed(chunk);
        while let Some(p) = parser.next_packet(eof) {
            assert_eq!(p.timestamp, 1 << 32 | 5);
            found.push((p.buffer_id, p.data[0]));
        }
    }
    (found, parser.corrupt, parser.truncated)
}

#[test]
fn finds_every_packet_whatever_the_chunk_size() {
    let mut s = b"noise\xBA\xBE".to_vec();
    s.extend(packet(7, S32, &[1; 64]));
    s.extend(packet(8, S32, &[2; 9]));
    s.extend(packet(7, S32, &[3; 64]));
    for step in [1, 3, 4, 31, 100, s.len()] {
        assert_eq!(parse(&s, step), (vec![(7, 1), (8, 2), (7, 3)], 0, false));
    }
}

#[test]
fn a_damaged_packet_does_not_hide_the_next_one() {
    let good = packet(7, S32, &[3; 64]);
    let mut bad_sum = packet(7, S32, &[1; 64]);
    *bad_sum.last_mut().unwrap() ^= 1;
    let mut huge = packet(7, S32, &[1; 64]);
    huge[20..24].copy_from_slice(&u32::MAX.to_le_bytes());
    // Claims more data than it has, so it covers the good packet.
    let mut long = packet(7, S32, &[1; 64]);
    long[20..24].copy_from_slice(&100u32.to_le_bytes());
    for bad in [bad_sum, huge, long] {
        assert_eq!(
            parse(&[bad, good.clone()].concat(), 10),
            (vec![(7, 3)], 1, false)
        );
    }
}

#[test]
fn reports_a_truncated_stream() {
    let s = packet(7, S32, &[1; 64]);
    assert_eq!(parse(&s[..s.len() - 1], 10), (vec![], 0, true));
    assert_eq!(parse(&s[..10], 10), (vec![], 0, true));
}

#[test]
fn decodes_the_format() {
    // 44.1 kHz, 6 channels, 24 bits in 32.
    let f = Format(1 << 31 | 7 << 19 | 5 << 14 | 2 << 12 | 3 << 10);
    assert_eq!(
        (f.is_audio(), f.rate(), f.channels()),
        (true, Some(44100), 6)
    );
    assert_eq!(
        (f.valid_bits(), f.container_bits(), f.is_float()),
        (24, 32, false)
    );
    assert_eq!(Format(1 << 31 | 15 << 19).rate(), None);
    assert!(!Format(0).is_audio());
}

fn run(name: &str, input: &[u8], args: &[&str]) -> (Option<i32>, String, PathBuf) {
    let dir = PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join(name);
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    fs::write(dir.join("in"), input).unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_sof-probes"))
        .args(["-p", "in"])
        .args(args)
        .current_dir(&dir)
        .output()
        .unwrap();
    (
        out.status.code(),
        String::from_utf8(out.stdout).unwrap(),
        dir,
    )
}

#[test]
fn writes_a_wav_file_and_a_summary() {
    let (code, out, dir) = run("wav", &packet(7, S32, &[1; 64]), &["-j"]);
    assert_eq!(code, Some(0));
    assert_eq!(
        out,
        "{\"buffers\":[{\"buffer_id\":7,\"file\":\"buffer_7.wav\",\"packets\":1,\"bytes\":64,\
         \"rate\":48000,\"channels\":2,\"valid_bits\":32,\"container_bits\":32,\"float\":false}],\
         \"corrupt_packets\":0,\"truncated\":false}\n"
    );
    let wav = fs::read(dir.join("buffer_7.wav")).unwrap();
    assert_eq!(wav[..12], *b"RIFF\x64\0\0\0WAVE");
    assert_eq!(wav[36..44], *b"data\x40\0\0\0");
    assert_eq!(wav[44..], [1; 64]);
}

#[test]
fn logs_go_to_stdout_only_when_asked() {
    let log = packet(0, 0, b"hello\n");
    let (code, out, dir) = run("log", &log, &["-l"]);
    assert_eq!((code, out.as_str()), (Some(0), "hello\n"));
    assert!(!dir.join("buffer_0.bin").exists());
    let (_, out, dir) = run("bin", &log, &[]);
    assert_eq!(out, "");
    assert_eq!(fs::read(dir.join("buffer_0.bin")).unwrap(), b"hello\n");
}

#[test]
fn failures_have_an_exit_status() {
    assert_eq!(run("empty", b"nothing here", &[]).0, Some(1));
    assert_eq!(run("missing", b"", &["-p", "absent"]).0, Some(1));
    assert_eq!(run("usage", b"", &["-l", "-j"]).0, Some(2));
}

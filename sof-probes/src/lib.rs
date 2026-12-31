// SPDX-License-Identifier: BSD-3-Clause
//! Parser for the SOF probes extraction stream.
//!
//! The layout is `struct probe_data_packet` from `ipc/probe_dma_frame.h` in
//! the SOF firmware: six little-endian words, the payload, then a 64-bit
//! checksum of the six words.

const SYNC: [u8; 4] = 0xBABE_BEBA_u32.to_le_bytes();
const HEADER: usize = 24;
const CHECKSUM: usize = 8;
/// A larger size can only come from a damaged header.
const MAX_DATA: usize = 16 << 20;

const RATES: [u32; 15] = [
    8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000, 64000, 88200, 96000, 128000,
    176400, 192000,
];

/// The format word of a packet.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Format(pub u32);

impl Format {
    /// False for firmware logs, which have no audio format.
    pub fn is_audio(self) -> bool {
        self.0 >> 31 == 1 && self.bits(23, 4) == 0
    }

    /// `None` when the firmware had no code for the rate.
    pub fn rate(self) -> Option<u32> {
        RATES.get(self.bits(19, 4) as usize).copied()
    }

    pub fn channels(self) -> u16 {
        self.bits(14, 5) as u16 + 1
    }

    pub fn valid_bits(self) -> u16 {
        (self.bits(12, 2) as u16 + 1) * 8
    }

    pub fn container_bits(self) -> u16 {
        (self.bits(10, 2) as u16 + 1) * 8
    }

    pub fn is_float(self) -> bool {
        self.bits(9, 1) == 1
    }

    fn bits(self, shift: u32, width: u32) -> u32 {
        self.0 >> shift & ((1 << width) - 1)
    }
}

#[derive(Debug, PartialEq, Eq)]
pub struct Packet<'a> {
    pub buffer_id: u32,
    pub format: Format,
    pub timestamp: u64,
    pub data: &'a [u8],
}

/// Finds the packets in a stream that arrives in pieces of any size.
#[derive(Default)]
pub struct Parser {
    buf: Vec<u8>,
    pos: usize,
    /// Damaged packets seen so far.
    pub corrupt: u64,
    /// The stream ended in the middle of a packet.
    pub truncated: bool,
}

impl Parser {
    pub fn feed(&mut self, data: &[u8]) {
        self.buf.drain(..self.pos);
        self.pos = 0;
        self.buf.extend_from_slice(data);
    }

    /// Returns the next valid packet, or `None` when more data is needed.
    /// Set `eof` once there is no more data. After a damaged packet the
    /// search resumes right after its sync word, so the packets that follow
    /// it are not lost.
    pub fn next_packet(&mut self, eof: bool) -> Option<Packet<'_>> {
        let (words, start, end) = loop {
            let rest = &self.buf[self.pos..];
            let Some(skip) = rest.windows(SYNC.len()).position(|w| w == SYNC) else {
                // The last bytes may be the start of a sync word.
                self.pos += rest.len().saturating_sub(SYNC.len() - 1);
                return None;
            };
            self.pos += skip;
            let rest = &rest[skip..];
            if rest.len() < HEADER {
                self.truncated |= eof;
                return None;
            }
            let words: [u32; 6] = std::array::from_fn(|i| {
                u32::from_le_bytes(rest[i * 4..i * 4 + 4].try_into().unwrap())
            });
            let end = HEADER + words[5] as usize;
            if words[5] as usize <= MAX_DATA {
                if let Some(sum) = rest.get(end..end + CHECKSUM) {
                    let want = words.iter().fold(0u32, |a, w| a.wrapping_add(*w));
                    if u64::from_le_bytes(sum.try_into().unwrap()) == u64::from(want) {
                        let start = self.pos;
                        self.pos += end + CHECKSUM;
                        break (words, start + HEADER, start + end);
                    }
                } else if !eof {
                    return None;
                } else {
                    self.truncated = true;
                    self.pos += SYNC.len();
                    continue;
                }
            }
            self.corrupt += 1;
            self.pos += SYNC.len();
        };
        Some(Packet {
            buffer_id: words[1],
            format: Format(words[2]),
            timestamp: u64::from(words[4]) << 32 | u64::from(words[3]),
            data: &self.buf[start..end],
        })
    }
}

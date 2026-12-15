use bytes::{Bytes, BytesMut};
use memchr::memchr;
use reqwest::Response;

use crate::{
    event::{Event, classify},
    server::MAX_PREAMBLE_BYTES,
};

pub async fn inspect(response: &mut Response) -> reqwest::Result<(bool, Bytes)> {
    let mut prefix = BytesMut::new();
    let mut block_start = 0;
    let mut line_start = 0;
    let mut scanned = 0;

    // Only inspect the prefix. After output starts, send the original bytes directly.
    while let Some(chunk) = response.chunk().await? {
        prefix.extend_from_slice(&chunk);
        let inspect_until = prefix.len().min(MAX_PREAMBLE_BYTES);

        while let Some(offset) = memchr(b'\n', &prefix[scanned..inspect_until]) {
            let end = scanned + offset;
            if end == line_start || (end == line_start + 1 && prefix[line_start] == b'\r') {
                match classify_block(&prefix[block_start..line_start]) {
                    Some(Event::Overload) => return Ok((true, prefix.freeze())),
                    None | Some(Event::Preamble) => {}
                    Some(_) => return Ok((false, prefix.freeze())),
                }
                block_start = end + 1;
            }
            line_start = end + 1;
            scanned = line_start;
        }
        scanned = prefix.len();

        if prefix.len() >= MAX_PREAMBLE_BYTES {
            return Ok((false, prefix.freeze()));
        }
    }

    let overloaded = classify_block(&prefix[block_start..]) == Some(Event::Overload);
    Ok((overloaded, prefix.freeze()))
}

fn classify_block(block: &[u8]) -> Option<Event> {
    let mut data = block.split(|byte| *byte == b'\n').filter_map(|line| {
        let line = line.strip_suffix(b"\r").unwrap_or(line);
        if line == b"data" {
            return Some(&b""[..]);
        }
        let value = line.strip_prefix(b"data:")?;
        Some(value.strip_prefix(b" ").unwrap_or(value))
    });

    let first = data.next()?;
    let Some(second) = data.next() else {
        return Some(classify(first));
    };

    let mut joined = first.to_vec();
    for line in std::iter::once(second).chain(data) {
        joined.push(b'\n');
        joined.extend_from_slice(line);
    }
    Some(classify(&joined))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_data_fields_only() {
        assert_eq!(classify_block(b": keepalive\r\n"), None);
        assert_eq!(classify_block(b"data: [DONE]\n"), Some(Event::Other));
        assert_eq!(
            classify_block(
                b"event: message\r\ndata: {\r\ndata: \"type\":\"response.created\"}\r\n"
            ),
            Some(Event::Preamble)
        );
    }
}

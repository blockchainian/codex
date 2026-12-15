use std::borrow::Cow;

use serde::{Deserialize, Deserializer};
use serde_json::value::RawValue;

#[derive(Debug, PartialEq, Eq)]
pub enum Event {
    Create,
    Preamble,
    Overload,
    Other,
}

#[derive(Deserialize)]
struct Error<'a> {
    #[serde(borrow, default)]
    code: Cow<'a, str>,
}

#[derive(Deserialize)]
struct Response<'a> {
    #[serde(borrow)]
    error: Option<Error<'a>>,
}

#[derive(Deserialize)]
struct Payload<'a> {
    #[serde(rename = "type", borrow, default)]
    kind: Cow<'a, str>,
    #[serde(borrow)]
    error: Option<Error<'a>>,
    #[serde(borrow)]
    response: Option<Response<'a>>,
    #[serde(borrow, default, deserialize_with = "read_status")]
    status: Option<&'a RawValue>,
    status_code: Option<&'a RawValue>,
}

pub fn is_overload(body: &[u8]) -> bool {
    serde_json::from_slice::<Response<'_>>(body)
        .ok()
        .is_some_and(|response| has_overload_code(response.error))
}

pub fn classify(data: &[u8]) -> Event {
    let Ok(payload) = serde_json::from_slice::<Payload<'_>>(data) else {
        return Event::Other;
    };

    match payload.kind.as_ref() {
        "response.create" => Event::Create,
        "response.created" | "response.in_progress" => Event::Preamble,
        "error"
            if has_overload_code(payload.error)
                && payload.status.or(payload.status_code).is_none_or(|status| {
                    let value = status.get();
                    value == "null" || value.parse::<f64>().is_ok_and(|status| status == 503.0)
                }) =>
        {
            Event::Overload
        }
        "response.failed"
            if has_overload_code(payload.response.and_then(|response| response.error)) =>
        {
            Event::Overload
        }
        _ => Event::Other,
    }
}

fn read_status<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<&'de RawValue>, D::Error> {
    <&RawValue>::deserialize(deserializer).map(Some)
}

fn has_overload_code(error: Option<Error<'_>>) -> bool {
    error.is_some_and(|error| error.code == "server_is_overloaded")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recognizes_only_the_overload_code() {
        assert!(is_overload(br#"{"error":{"code":"server_is_overloaded"}}"#));
        assert!(!is_overload(
            br#"{"error":{"message":"server_is_overloaded"}}"#
        ));
        assert_eq!(
            classify(br#"{"type":"error","error":{"code":"server_is_overloaded"}}"#),
            Event::Overload
        );
        assert_eq!(
            classify(
                br#"{"type":"error","status_code":503,"error":{"code":"server_is_overloaded"}}"#
            ),
            Event::Overload
        );
        assert_eq!(classify(br#"{"type":"response.failed","response":{"error":{"code":"server_is_overloaded"}}}"#), Event::Overload);
        assert_eq!(
            classify(br#"{"type":"error","status":429,"error":{"code":"server_is_overloaded"}}"#),
            Event::Other
        );
        assert_eq!(
            classify(br#"{"type":"error","error":{"code":"rate_limit_exceeded"}}"#),
            Event::Other
        );
        assert_eq!(
            classify(br#"{"type":"error","status":null,"status_code":429,"error":{"code":"server_is_overloaded"}}"#),
            Event::Overload
        );
        assert_eq!(
            classify(br#"{"type":"response.\u0063reated"}"#),
            Event::Preamble
        );
        assert_eq!(classify(b"[DONE]"), Event::Other);
    }
}

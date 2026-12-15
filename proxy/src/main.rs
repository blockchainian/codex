mod event;
mod http_proxy;
mod server;
mod sse;
mod websocket;

use std::time::Duration;

use axum::serve::ListenerExt;
use clap::Parser;
use tokio::net::TcpListener;
use tracing::level_filters::LevelFilter;

#[derive(Parser)]
#[command(
    about = "Retry server_is_overloaded on Codex Responses requests",
    version
)]
struct Args {
    #[arg(long, default_value = "127.0.0.1")]
    host: String,
    #[arg(long, default_value_t = 20000)]
    port: u16,
    #[arg(long, default_value = "https://chatgpt.com")]
    upstream: reqwest::Url,
    #[arg(long, default_value_t = 0)]
    retry_delay_ms: u64,
    /// Maximum retries per request or turn. Zero is unlimited.
    #[arg(long, default_value_t = 0)]
    max_retries: usize,
    #[arg(long, default_value = "info")]
    log_level: LevelFilter,
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> server::Result<()> {
    let args = Args::parse();
    tracing_subscriber::fmt()
        .with_max_level(args.log_level)
        .with_ansi(false)
        .with_writer(std::io::stderr)
        .init();

    let app = server::build(
        args.upstream,
        args.max_retries,
        Duration::from_millis(args.retry_delay_ms),
    )?;
    let listener = TcpListener::bind((args.host.as_str(), args.port)).await?;
    tracing::info!(address = %listener.local_addr()?, "Proxy listening");
    axum::serve(
        listener.tap_io(|socket| {
            let _ = socket.set_nodelay(true);
        }),
        app,
    )
    .await?;

    Ok(())
}

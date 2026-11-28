use clap::Parser;
use mock_upstream::{bind, serve, App, Options};
use tokio::task::JoinSet;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let options = Options::parse();
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(options.workers)
        .enable_all()
        .build()?;
    runtime.block_on(async move {
        let mut listeners = Vec::with_capacity(options.listen.len());
        for address in &options.listen {
            let listener = bind(*address)?;
            eprintln!("mock-upstream listening on {}", listener.local_addr()?);
            listeners.push(listener);
        }
        let app = App::new(options);
        let mut servers = JoinSet::new();
        for listener in listeners {
            servers.spawn(serve(listener, app.clone()));
        }
        tokio::select! {
            result = tokio::signal::ctrl_c() => result?,
            Some(result) = servers.join_next() => match result {
                Ok(result) => result?,
                Err(error) => return Err(error.into()),
            },
        }
        Ok(())
    })
}

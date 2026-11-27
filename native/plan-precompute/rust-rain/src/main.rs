use ras_plan_dss_rain::{Dss6Rain, RainResult, RainSource, SimulationWindow};
use std::{env, fs, io, path::PathBuf};

fn main() -> RainResult<()> {
    let args: Vec<_> = env::args_os().skip(1).map(PathBuf::from).collect();
    let [plan, flow, options @ ..] = args.as_slice() else {
        return Err(usage());
    };
    if !matches!(options, [] | [_])
        || options
            .first()
            .is_some_and(|value| value != "--p06-event-window")
    {
        return Err(usage());
    }
    let window = SimulationWindow::parse(&fs::read_to_string(plan)?)?;
    let source = RainSource::parse(&fs::read_to_string(flow)?)?;
    let dss = source.resolve(flow.parent().unwrap_or_else(|| std::path::Path::new(".")))?;
    let rain = if options.is_empty() {
        Dss6Rain::open(dss, source, window)?
    } else {
        Dss6Rain::open_with_neighbors(dss, source, window, 2, 0)?
    };
    let receipt = rain.decode(|_, _| Ok(()))?;
    serde_json::to_writer_pretty(io::stdout().lock(), &receipt)?;
    println!();
    Ok(())
}

fn usage() -> Box<dyn std::error::Error + Send + Sync> {
    io::Error::new(
        io::ErrorKind::InvalidInput,
        "usage: ras-plan-dss-rain BALD_EAGLE.p06 BALD_EAGLE.u03 [--p06-event-window]",
    )
    .into()
}

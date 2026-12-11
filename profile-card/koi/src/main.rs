//! Vẽ cá git-koi với kiểu bơi do mình chọn (mặc định: cruise, bơi qua lại cả ao).
//! Dùng: koi-swim SNAPSHOT OUT.gif BODY WIDTHxHEIGHT [BEHAVIOR]
use git_koi::behavior::Behavior;
use git_koi::coat::KoiBody;
use git_koi::history::AccountSnapshot;
use git_koi::koi::derive_koi_development;
use git_koi::output::{ExportScale, encode_gif_scaled};
use git_koi::pond::PondSize;
use git_koi::render::SwimLoop;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 5 {
        eprintln!("usage: koi-swim SNAPSHOT OUT.gif BODY WIDTHxHEIGHT [BEHAVIOR]");
        std::process::exit(2);
    }
    let snapshot: AccountSnapshot = serde_json::from_str(&std::fs::read_to_string(&args[1])?)?;
    let development = derive_koi_development(&snapshot)?;
    let body: KoiBody = args[3].parse().map_err(|_| format!("bad body {}", args[3]))?;
    let pond: PondSize = args[4].parse().map_err(|_| format!("bad size {}", args[4]))?;
    let behavior: Behavior = args.get(5).map(String::as_str).unwrap_or("cruise")
        .parse().map_err(|_| "bad behavior")?;
    let swim = SwimLoop::new(&development, body, behavior, pond);
    let frames = (0..swim.frame_count()).map(|i| swim.render_frame(i));
    std::fs::write(&args[2], encode_gif_scaled(frames, ExportScale::new(1).map_err(|e| e.to_string())?)?)?;
    println!("{behavior}, {body} body, {pond} pond -> {}", args[2]);
    Ok(())
}

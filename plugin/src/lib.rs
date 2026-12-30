// A button asks for a local dialog. No file access, launch, upload or model edits.
wit_bindgen::generate!({world: "command-plugin"});
use craft::plugin::{commands, types::PluginError, user_storage};
use serde_json::{json, Value};

struct Library;
impl exports::craft::plugin::entry::Guest for Library {
    fn execute(entry: String, _params: String) -> Result<String, PluginError> {
        let docs: Value = commands::run("document.list", "{}")
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default();
        let active = docs["documents"]
            .as_array()
            .and_then(|rows| rows.iter().find(|doc| doc["active"] == true));
        let seq = user_storage::get("request")?
            .and_then(|s| serde_json::from_str::<Value>(&s).ok())
            .and_then(|v| v["seq"].as_u64())
            .unwrap_or(0);
        let req = json!({"task":entry, "seq":seq.wrapping_add(1), "active":active});
        user_storage::set("request", &req.to_string())?;
        Ok("{}".into())
    }
}
export!(Library);

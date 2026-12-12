//! One target per Windows Boot Manager device path. A shared BCD is handled by Windows.
extern crate alloc;
use alloc::{format, string::String, vec::Vec};

pub const PATH: &str = r"\EFI\Microsoft\Boot\bootmgfw.efi";
pub const ALIAS: &str = "auto-windows";

pub struct Target<H> {
    pub volume: H,
    pub id: String,
    pub partition: String,
    pub device: String,
    pub local: bool,
}

pub fn discover<H: Copy + Eq>(
    own: Option<H>,
    handles: &[H],
    mut probe: impl FnMut(H) -> Option<(Vec<u8>, Option<String>, String)>,
) -> Vec<Target<H>> {
    let mut found = Vec::new();
    for h in own.into_iter().chain(handles.iter().copied().filter(|h| Some(*h) != own)) {
        let Some((path, guid, device)) = probe(h) else { continue };
        if found.iter().any(|(p, _)| p == &path) { continue; }
        // Include the device path even on GPT: cloned drives can have identical GUIDs.
        let key = path.iter().fold(0xcbf29ce484222325u64, |v, b| {
            (v ^ u64::from(*b)).wrapping_mul(0x100000001b3)
        });
        found.push((path, Target {
            volume: h,
            device,
            id: format!("{ALIAS}-{key:016x}"),
            partition: guid.unwrap_or_else(|| format!("UEFI {key:016x}")),
            local: Some(h) == own,
        }));
    }
    found.sort_by(|(_, a), (_, b)| b.local.cmp(&a.local).then(a.id.cmp(&b.id)));
    found.into_iter().map(|(_, t)| t).collect()
}

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Selection { Choose, Boot(usize) }

pub fn select<H>(targets: &[Target<H>], id: &str) -> Option<Selection> {
    if id == ALIAS {
        return match targets.len() {
            0 => None,
            1 => Some(Selection::Boot(0)),
            _ => Some(Selection::Choose),
        };
    }
    targets.iter().position(|t| t.id == id).map(Selection::Boot)
}

#[cfg(test)]
mod tests {
    use super::*;
    use Selection::*;

    fn probe(h: u8) -> Option<(Vec<u8>, Option<String>, String)> {
        (h > 1).then(|| (vec![h % 10], Some("cloned-guid".into()), format!("Sata({h})")))
    }

    #[test]
    fn foreign_only_and_absent() {
        let empty = discover(Some(1), &[1], probe);
        assert_eq!(select(&empty, ALIAS), None);
        let one = discover(Some(1), &[1, 2, 12], probe);
        assert_eq!(select(&one, ALIAS), Some(Boot(0)));
        assert_eq!(one[0].volume, 2);
    }

    #[test]
    fn independent_managers_keep_their_ids() {
        let a = discover(Some(3), &[1, 2, 3, 4], probe);
        let b = discover(Some(3), &[4, 2], probe);
        assert_eq!(a.len(), 3);
        assert_eq!(a[0].volume, 3);
        assert_eq!(select(&a, ALIAS), Some(Choose));
        for target in &a {
            let Some(Boot(i)) = select(&b, &target.id) else { panic!() };
            assert_eq!(b[i].volume, target.volume);
        }
        assert_eq!(select(&a, "auto-windows-missing"), None);
    }
}

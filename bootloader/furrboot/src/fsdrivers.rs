//! UEFI file-system drivers shipped next to FurrBoot in `\EFI\FurrOS\drivers\*.efi` — for FurrOS the Btrfs one
//! from efifs (https://github.com/pbatard/efifs, GPL-3.0, read-only, built from GRUB's file-system code).
//! With it the firmware reads the FurrOS Btrfs partition itself, so kernels and snapshots start straight from
//! it instead of being copied to an EFI partition that Windows made 100–200 MiB small.
//!
//! A driver started by an application only installs its Driver Binding; it has to be connected to the
//! controllers afterwards (UEFI 2.10 §7.3.12 ConnectController — what the efifs README does with `map -r`).

use alloc::format;
use alloc::string::{String, ToString};
use alloc::vec::Vec;
use uefi::boot::{self, OpenProtocolAttributes, OpenProtocolParams};
use uefi::proto::media::block::BlockIO;
use uefi::proto::unsafe_protocol;
use uefi::fs::FileSystem;
use uefi::proto::loaded_image::LoadedImage;
use uefi::proto::media::fs::SimpleFileSystem;
use uefi::{CString16, Handle, Status};

// The uefi crate exposes root-bridge I/O, but not per-device EFI_PCI_IO_PROTOCOL.
// UEFI 2.10 §14.4: prefix through Pci.Read, after PollMem, PollIo, Mem and Io.
#[repr(C)]
#[unsafe_protocol("4cf5b200-68b8-4ca5-9eec-b23e3f50029a")]
struct PciIo {
    preceding_functions: [*const core::ffi::c_void; 6],
    read_config: unsafe extern "efiapi" fn(*const Self, u32, u32, usize, *mut u8) -> Status,
}

fn is_storage(h: Handle) -> bool {
    // GET_PROTOCOL leaves any driver already managing the device attached.
    let Ok(pci) = (unsafe {
        boot::open_protocol::<PciIo>(
            OpenProtocolParams { handle: h, agent: boot::image_handle(), controller: None },
            OpenProtocolAttributes::GetProtocol,
        )
    }) else { return false };
    let mut class = 0u8;
    // EfiPciIoWidthUint8, PCI base class at offset 0x0b, one byte.
    let status = unsafe { (pci.read_config)(&*pci, 0, 0x0b, 1, &mut class) };
    status == Status::SUCCESS && class == 0x01
}

/// Firmware may have initialized only the device in BootOrder. Bind storage
/// controllers first, then any block devices already exposed on other buses.
pub fn connect_storage() {
    for h in boot::find_handles::<PciIo>().unwrap_or_default() {
        if is_storage(h) { let _ = boot::connect_controller(h, &[], None, true); }
    }
    for h in boot::find_handles::<BlockIO>().unwrap_or_default() {
        let _ = boot::connect_controller(h, &[], None, true);
    }
}

/// Load and start every driver found. The caller connects storage after this returns. Returns lines for the F12 screen.
pub fn load() -> Vec<String> {
    let mut diag = Vec::new();
    let own = boot::open_protocol_exclusive::<LoadedImage>(boot::image_handle()).ok().and_then(|li| li.device());
    let Some(dev) = own else { return diag };
    // list the drivers first, then let go of the file system (loading opens it again through the firmware)
    let names: Vec<String> = {
        let Ok(sfs) = boot::open_protocol_exclusive::<SimpleFileSystem>(dev) else { return diag };
        let mut fs = FileSystem::new(sfs);
        let Ok(dir) = CString16::try_from("\\EFI\\FurrOS\\drivers") else { return diag };
        match fs.read_dir(dir.as_ref()) {
            Ok(it) => it.flatten()
                .filter(|i| !i.is_directory())
                .map(|i| i.file_name().to_string())
                .filter(|n| n.to_ascii_lowercase().ends_with("x64.efi"))
                .collect(),
            Err(_) => return diag,
        }
    };
    for n in &names {
        let path = format!("\\EFI\\FurrOS\\drivers\\{n}");
        match crate::launch::load_file_image(dev, &path).and_then(|img| boot::start_image(img).map(|_| img)) {
            Ok(_) => diag.push(format!("fs driver {n}: started")),
            Err(e) => diag.push(format!("fs driver {n}: {:?}", e.status())),
        }
    }
    diag
}

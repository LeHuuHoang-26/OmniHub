//! High-speed 64-bit MTProto file reader with:
//! - Strict 64-bit `upload.getFile` offsets (zero `i32` overflow on >2 GB / 4 GB videos)
//! - Exact `CHUNK_SIZE` (512 KB) offset alignment (zero `OFFSET_INVALID` on arbitrary HTTP Range seeks)
//! - Per-file DC migration cache (`303 FILE_MIGRATE_X` remembered across seeks & parallel chunks)
//! - 4-way ordered parallel read-ahead pipeline (2 MB in-flight buffer) with instant drop-cancellation
//! - Telegram `PhotoSize::Stripped` instant JPEG reconstruction (`thumb_blur`)

use grammers_client::grammers_tl_types as tl;
use grammers_client::{Client, InvocationError};
use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Mutex as StdMutex};
use tokio::sync::mpsc;

pub const MTPROTO_CHUNK_SIZE: u64 = 512 * 1024; // 524,288 bytes (Telegram max & fastest limit)
pub const PREFETCH_CONCURRENCY: usize = 4; // 4 parallel 512 KB chunks = 2 MB read-ahead pipeline

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AlignedRangePlan {
    pub aligned_start: u64,
    pub initial_drop: usize,
    pub want_len: u64,
    pub total_chunks: u64,
}

/// Align an arbitrary 64-bit HTTP byte range `[start, end]` (inclusive) to Telegram's
/// `MTPROTO_CHUNK_SIZE` boundary so `offset % limit == 0` ALWAYS holds (even on >2 GB files).
pub fn align_mtproto_range(start: u64, end: u64, chunk_size: u64) -> AlignedRangePlan {
    let cs = chunk_size.max(4096);
    let aligned_start = (start / cs) * cs;
    let initial_drop = (start - aligned_start) as usize;
    let want_len = end.saturating_sub(start).saturating_add(1);
    let total_fetch_bytes = (initial_drop as u64).saturating_add(want_len);
    let total_chunks = (total_fetch_bytes + cs - 1) / cs;
    AlignedRangePlan {
        aligned_start,
        initial_drop,
        want_len,
        total_chunks: total_chunks.max(1),
    }
}

#[derive(Debug)]
pub enum ChunkFetchError {
    FileReferenceExpired,
    Fatal(String),
}

/// Fetch a single 64-bit aligned chunk directly via `upload.getFile`, reusing cached `dc_id`
/// when available and caching `303 FILE_MIGRATE_X` redirects for all subsequent parallel chunks.
pub async fn fetch_mtproto_chunk(
    client: &Client,
    location: &tl::enums::InputFileLocation,
    offset: u64,
    limit: u64,
    dc_key: &str,
    dc_cache: &Arc<StdMutex<HashMap<String, i32>>>,
) -> Result<Vec<u8>, ChunkFetchError> {
    let req = tl::functions::upload::GetFile {
        precise: false,
        cdn_supported: false,
        location: location.clone(),
        offset: offset as i64,
        limit: limit as i32,
    };

    let mut dc: Option<i32> = dc_cache.lock().unwrap().get(dc_key).copied();
    let mut attempts = 0u8;

    loop {
        attempts += 1;
        let res = match dc {
            None => client.invoke(&req).await,
            Some(d) => client.invoke_in_dc(&req, d).await,
        };

        match res {
            Ok(tl::enums::upload::File::File(f)) => {
                if let Some(d) = dc {
                    let mut map = dc_cache.lock().unwrap();
                    if map.len() > 2048 {
                        map.clear();
                    }
                    map.insert(dc_key.to_string(), d);
                }
                return Ok(f.bytes);
            }
            Ok(tl::enums::upload::File::CdnRedirect(_)) => {
                return Err(ChunkFetchError::Fatal(
                    "Telegram trả về CDN redirect chưa hỗ trợ.".to_string(),
                ));
            }
            Err(InvocationError::Rpc(rpc)) if rpc.code == 303 && attempts <= 3 => {
                if let Some(new_dc) = rpc.value {
                    let d = new_dc as i32;
                    dc = Some(d);
                    dc_cache.lock().unwrap().insert(dc_key.to_string(), d);
                    continue;
                }
                return Err(ChunkFetchError::Fatal(format!("FILE_MIGRATE không rõ DC: {}", rpc)));
            }
            Err(InvocationError::Rpc(rpc))
                if rpc.name.contains("FILE_REFERENCE") =>
            {
                return Err(ChunkFetchError::FileReferenceExpired);
            }
            Err(InvocationError::Rpc(rpc)) if rpc.code == 420 && attempts <= 3 => {
                let wait_sec = rpc.value.unwrap_or(1).min(5) as u64;
                tokio::time::sleep(std::time::Duration::from_secs(wait_sec)).await;
                continue;
            }
            Err(e) => {
                if attempts <= 2 && !matches!(e, InvocationError::Rpc(_)) {
                    tokio::time::sleep(std::time::Duration::from_millis(180)).await;
                    continue;
                }
                return Err(ChunkFetchError::Fatal(format!("{}", e)));
            }
        }
    }
}

/// Spawn a 4-way ordered parallel read-ahead reader over `[start, end]` (inclusive).
/// Returns an `mpsc::Receiver` delivering exact byte slices in strict order.
/// Dropping the receiver immediately aborts all in-flight prefetch tasks (instant seek responsiveness).
pub fn spawn_parallel_range_reader(
    client: Client,
    location: tl::enums::InputFileLocation,
    start: u64,
    end: u64,
    dc_key: String,
    dc_cache: Arc<StdMutex<HashMap<String, i32>>>,
) -> mpsc::Receiver<Result<Vec<u8>, ChunkFetchError>> {
    let plan = align_mtproto_range(start, end, MTPROTO_CHUNK_SIZE);
    let (tx, rx) = mpsc::channel(PREFETCH_CONCURRENCY + 2);

    tokio::spawn(async move {
        let mut inflight: VecDeque<(
            u64,
            tokio::task::JoinHandle<Result<Vec<u8>, ChunkFetchError>>,
        )> = VecDeque::with_capacity(PREFETCH_CONCURRENCY);

        let mut next_chunk_idx = 0u64;
        let max_chunks = plan.total_chunks;
        let mut drop_prefix = plan.initial_drop;
        let mut remaining = plan.want_len;

        // Prime up to PREFETCH_CONCURRENCY chunks in parallel.
        // If DC isn't cached yet, fetch chunk 0 first so all subsequent parallel chunks hit the right DC directly.
        let dc_known = dc_cache.lock().unwrap().contains_key(&dc_key);
        let initial_burst = if dc_known {
            PREFETCH_CONCURRENCY as u64
        } else {
            1
        };

        let spawn_one = |chunk_idx: u64,
                         c: &Client,
                         loc: &tl::enums::InputFileLocation,
                         dk: &str,
                         dcc: &Arc<StdMutex<HashMap<String, i32>>>| {
            let offset = plan.aligned_start + chunk_idx * MTPROTO_CHUNK_SIZE;
            let c2 = c.clone();
            let loc2 = loc.clone();
            let dk2 = dk.to_string();
            let dcc2 = dcc.clone();
            tokio::spawn(async move {
                fetch_mtproto_chunk(&c2, &loc2, offset, MTPROTO_CHUNK_SIZE, &dk2, &dcc2).await
            })
        };

        while next_chunk_idx < max_chunks && (inflight.len() as u64) < initial_burst {
            let h = spawn_one(next_chunk_idx, &client, &location, &dc_key, &dc_cache);
            inflight.push_back((next_chunk_idx, h));
            next_chunk_idx += 1;
        }

        while let Some((_idx, handle)) = inflight.pop_front() {
            // Stop immediately if consumer closed (browser seeked/closed or download cancelled)
            if tx.is_closed() {
                handle.abort();
                for (_, h) in inflight.drain(..) {
                    h.abort();
                }
                return;
            }

            let chunk_res = match handle.await {
                Ok(r) => r,
                Err(_) => Err(ChunkFetchError::Fatal("Tác vụ tải chunk bị hủy.".to_string())),
            };

            match chunk_res {
                Ok(mut bytes) => {
                    let is_eof = (bytes.len() as u64) < MTPROTO_CHUNK_SIZE;

                    // Refill parallel pipeline up to PREFETCH_CONCURRENCY while more chunks are needed
                    if !is_eof && !tx.is_closed() {
                        while next_chunk_idx < max_chunks && inflight.len() < PREFETCH_CONCURRENCY {
                            let h = spawn_one(next_chunk_idx, &client, &location, &dc_key, &dc_cache);
                            inflight.push_back((next_chunk_idx, h));
                            next_chunk_idx += 1;
                        }
                    }

                    if drop_prefix > 0 {
                        if bytes.len() <= drop_prefix {
                            drop_prefix -= bytes.len();
                            if is_eof {
                                break;
                            }
                            continue;
                        }
                        bytes = bytes.split_off(drop_prefix);
                        drop_prefix = 0;
                    }

                    if (bytes.len() as u64) > remaining {
                        bytes.truncate(remaining as usize);
                    }
                    remaining = remaining.saturating_sub(bytes.len() as u64);

                    if !bytes.is_empty() && tx.send(Ok(bytes)).await.is_err() {
                        for (_, h) in inflight.drain(..) {
                            h.abort();
                        }
                        return;
                    }

                    if remaining == 0 || is_eof {
                        for (_, h) in inflight.drain(..) {
                            h.abort();
                        }
                        break;
                    }
                }
                Err(e) => {
                    for (_, h) in inflight.drain(..) {
                        h.abort();
                    }
                    let _ = tx.send(Err(e)).await;
                    return;
                }
            }
        }
    });

    rx
}

/// Reconstruct a valid JPEG from Telegram's `PhotoSize::Stripped` compact thumbnail payload.
/// Spec: https://core.telegram.org/api/files#stripped-thumbnails
pub fn reconstruct_stripped_jpeg(bytes: &[u8]) -> Option<Vec<u8>> {
    if bytes.len() < 3 || bytes[0] != 0x01 {
        return None;
    }
    let mut out = vec![
        0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0x4a, 0x46, 0x49, 0x46, 0x00, 0x01, 0x01, 0x00,
        0x00, 0x01, 0x00, 0x01, 0x00, 0x00, 0xff, 0xdb, 0x00, 0x43, 0x00, 0x28, 0x1c, 0x1e,
        0x23, 0x1e, 0x19, 0x28, 0x23, 0x21, 0x23, 0x2d, 0x2b, 0x28, 0x30, 0x3c, 0x64, 0x41,
        0x3c, 0x37, 0x37, 0x3c, 0x7b, 0x58, 0x5d, 0x49, 0x64, 0x91, 0x80, 0x99, 0x96, 0x8f,
        0x80, 0x8c, 0x8a, 0xa0, 0xb4, 0xe6, 0xc3, 0xa0, 0xaa, 0xda, 0xad, 0x8a, 0x8c, 0xc8,
        0xff, 0xcb, 0xda, 0xee, 0xf5, 0xff, 0xff, 0xff, 0x9b, 0xc1, 0xff, 0xff, 0xff, 0xfa,
        0xff, 0xe6, 0xfd, 0xff, 0xf8, 0xff, 0xdb, 0x00, 0x43, 0x01, 0x2b, 0x2d, 0x2d, 0x3c,
        0x35, 0x3c, 0x76, 0x41, 0x41, 0x76, 0xf8, 0xa5, 0x8c, 0xa5, 0xf8, 0xf8, 0xf8, 0xf8,
        0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8,
        0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8,
        0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xf8, 0xff, 0xc0, 0x00, 0x11, 0x08, 0x00,
        0x00, 0x00, 0x00, 0x03, 0x01, 0x22, 0x00, 0x02, 0x11, 0x01, 0x03, 0x11, 0x01, 0xff,
        0xc4, 0x00, 0x1f, 0x00, 0x00, 0x01, 0x05, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07,
        0x08, 0x09, 0x0a, 0x0b, 0xff, 0xc4, 0x00, 0xb5, 0x10, 0x00, 0x02, 0x01, 0x03, 0x03,
        0x02, 0x04, 0x03, 0x05, 0x05, 0x04, 0x04, 0x00, 0x00, 0x01, 0x7d, 0x01, 0x02, 0x03,
        0x00, 0x04, 0x11, 0x05, 0x12, 0x21, 0x31, 0x41, 0x06, 0x13, 0x51, 0x61, 0x07, 0x22,
        0x71, 0x14, 0x32, 0x81, 0x91, 0xa1, 0x08, 0x23, 0x42, 0xb1, 0xc1, 0x15, 0x52, 0xd1,
        0xf0, 0x24, 0x33, 0x62, 0x72, 0x82, 0x09, 0x0a, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x25,
        0x26, 0x27, 0x28, 0x29, 0x2a, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3a, 0x43, 0x44,
        0x45, 0x46, 0x47, 0x48, 0x49, 0x4a, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5a,
        0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69, 0x6a, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78,
        0x79, 0x7a, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8a, 0x92, 0x93, 0x94, 0x95,
        0x96, 0x97, 0x98, 0x99, 0x9a, 0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa8, 0xa9, 0xaa,
        0xb2, 0xb3, 0xb4, 0xb5, 0xb6, 0xb7, 0xb8, 0xb9, 0xba, 0xc2, 0xc3, 0xc4, 0xc5, 0xc6,
        0xc7, 0xc8, 0xc9, 0xca, 0xd2, 0xd3, 0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xda, 0xe1,
        0xe2, 0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8, 0xe9, 0xea, 0xf1, 0xf2, 0xf3, 0xf4, 0xf5,
        0xf6, 0xf7, 0xf8, 0xf9, 0xfa, 0xff, 0xc4, 0x00, 0x1f, 0x01, 0x00, 0x03, 0x01, 0x01,
        0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01,
        0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0a, 0x0b, 0xff, 0xc4, 0x00, 0xb5,
        0x11, 0x00, 0x02, 0x01, 0x02, 0x04, 0x04, 0x03, 0x04, 0x07, 0x05, 0x04, 0x04, 0x00,
        0x01, 0x02, 0x77, 0x00, 0x01, 0x02, 0x03, 0x11, 0x04, 0x05, 0x21, 0x31, 0x06, 0x12,
        0x41, 0x51, 0x07, 0x61, 0x71, 0x13, 0x22, 0x32, 0x81, 0x08, 0x14, 0x42, 0x91, 0xa1,
        0xb1, 0xc1, 0x09, 0x23, 0x33, 0x52, 0xf0, 0x15, 0x62, 0x72, 0xd1, 0x0a, 0x16, 0x24,
        0x34, 0xe1, 0x25, 0xf1, 0x17, 0x18, 0x19, 0x1a, 0x26, 0x27, 0x28, 0x29, 0x2a, 0x35,
        0x36, 0x37, 0x38, 0x39, 0x3a, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49, 0x4a, 0x53,
        0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5a, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69,
        0x6a, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7a, 0x82, 0x83, 0x84, 0x85, 0x86,
        0x87, 0x88, 0x89, 0x8a, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9a, 0xa2,
        0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa8, 0xa9, 0xaa, 0xb2, 0xb3, 0xb4, 0xb5, 0xb6, 0xb7,
        0xb8, 0xb9, 0xba, 0xc2, 0xc3, 0xc4, 0xc5, 0xc6, 0xc7, 0xc8, 0xc9, 0xca, 0xd2, 0xd3,
        0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xda, 0xe2, 0xe3, 0xe4, 0xe5, 0xe6, 0xe7, 0xe8,
        0xe9, 0xea, 0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7, 0xf8, 0xf9, 0xfa, 0xff, 0xda, 0x00,
        0x0c, 0x03, 0x01, 0x00, 0x02, 0x11, 0x03, 0x11, 0x00, 0x3f, 0x00,
    ];
    out[164] = bytes[1];
    out[166] = bytes[2];
    out.extend_from_slice(&bytes[3..]);
    out.extend_from_slice(&[0xff, 0xd9]);
    Some(out)
}

//! Comprehensive Rust unit tests for OmniHub-Rust core & all ported modules.

#[cfg(test)]
mod tests {
    use crate::server::bots::parse_bot_ui_manifest;
    use crate::server::lumiscan::models::{
        compute_semester_time_info, compute_week1_monday, default_period_slots, normalize_to_monday,
        pick_course_color, CourseItem, ScheduleProfile, Session,
    };
    use crate::server::lumiscan::schedule::{
        detect_conflicts, format_sessions, format_weeks, parse_dut_excel_schedule,
        parse_dut_text_schedule, parse_excel_file, parse_weeks, strip_accents,
    };
    use crate::server::lumiscan::storage::{export_csv, export_ics, merge_courses};
    use crate::win_sys::{get_process_ram_mb, global_job, parse_hotkey_spec};

    #[test]
    fn test_01_win_job_ram_and_hotkeys() {
        assert!(global_job().is_active(), "Windows Job Object should be active");
        let ram = get_process_ram_mb(std::process::id());
        assert!(ram > 0.5 && ram < 500.0, "Process RAM should be reasonable: {} MB", ram);
        assert!(parse_hotkey_spec("alt+m").is_some());
        assert!(parse_hotkey_spec("ctrl+alt+f5").is_some());
        assert!(parse_hotkey_spec("m").is_none());
        assert!(parse_hotkey_spec("badmod+x").is_none());
    }

    #[test]
    fn test_02_lumiscan_schedule_weeks_and_conflicts() {
        assert_eq!(strip_accents("Thứ 2: Lập trình ĐH Bách Khoa"), "Thu 2: Lap trinh DH Bach Khoa");
        let w = parse_weeks("22-25;29-31");
        assert_eq!(w, vec![22, 23, 24, 25, 29, 30, 31]);
        assert_eq!(format_weeks(&w), "22-25;29-31");

        let s_ex = parse_dut_excel_schedule("6-7,B102;;;;;;");
        assert_eq!(s_ex.len(), 1);
        assert_eq!(s_ex[0].day, 2);
        assert_eq!((s_ex[0].start_period, s_ex[0].end_period), (6, 7));
        assert_eq!(s_ex[0].room, "B102");

        let s_txt = parse_dut_text_schedule("Thứ 4: 3-5, H307; Thứ 6, 1-2, E2.403");
        assert_eq!(s_txt.len(), 2);
        assert_eq!(s_txt[0].day, 4);
        assert_eq!(s_txt[1].room, "E2.403");
        assert!(format_sessions(&s_txt).contains("Thứ 4: 3-5, H307"));

        let c1 = CourseItem {
            id: "1".into(),
            code: "102001".into(),
            name: "Môn A".into(),
            sessions: vec![Session { day: 3, start_period: 1, end_period: 3, room: "H201".into() }],
            weeks: vec![22, 23],
            ..CourseItem::default()
        };
        let c2 = CourseItem {
            id: "2".into(),
            code: "102002".into(),
            name: "Môn B".into(),
            sessions: vec![Session { day: 3, start_period: 2, end_period: 4, room: "H202".into() }],
            weeks: vec![23, 24],
            ..CourseItem::default()
        };
        let conflicts = detect_conflicts(&[c1.clone(), c2.clone()]);
        assert_eq!(conflicts.len(), 1);

        let merged = merge_courses(&[c1], &[c2]);
        assert_eq!(merged.len(), 2);
    }

    #[test]
    fn test_03_lumiscan_semester_dates_csv_ics_and_excel() {
        assert_eq!(normalize_to_monday("2026-12-17"), "2026-12-14");
        assert_eq!(compute_week1_monday("2026-12-17", 2), "2026-12-07");
        assert_eq!(pick_course_color("1020111"), pick_course_color("1020111"));

        let prof = ScheduleProfile {
            id: "hk1".into(),
            name: "Học kỳ 1".into(),
            week1_monday: "2026-12-14".into(),
            anchor_week: 1,
            period_times: Vec::new(),
            courses: vec![CourseItem {
                id: "c1".into(),
                code: "1022021".into(),
                name: "Công nghệ phần mềm".into(),
                credits: Some(3.0),
                lecturer: "Võ Đức Hoàng".into(),
                sessions: vec![Session { day: 6, start_period: 9, end_period: 10, room: "E2.403".into() }],
                weeks: vec![1, 2, 3],
                ..CourseItem::default()
            }
            .normalize()],
        };

        let info = compute_semester_time_info(&prof, &default_period_slots());
        assert_eq!(info["configured"], true);
        assert_eq!(info["week1_monday"], "2026-12-14");

        let csv = export_csv(&prof);
        assert!(csv.contains("Công nghệ phần mềm"));
        let ics = export_ics(&prof, &default_period_slots());
        assert!(ics.contains("BEGIN:VCALENDAR"));
        assert!(ics.contains("E2.403"));

        // CSV timetable parser round-trip
        let tmp = std::env::temp_dir().join("omnihub_rust_test_sched.csv");
        std::fs::write(
            &tmp,
            "Mã học phần,Tên học phần,TC,Giảng viên,Thời khóa biểu,Tuần học\n1022021,Lập trình Rust,3,GV A,\"Thứ 2: 1-3, H201\",1-15\n",
        )
        .unwrap();
        let parsed = parse_excel_file(&tmp, None).unwrap();
        let _ = std::fs::remove_file(&tmp);
        assert_eq!(parsed.courses.len(), 1);
        assert_eq!(parsed.courses[0].name, "Lập trình Rust");
        assert_eq!(parsed.courses[0].sessions.len(), 1);
        assert_eq!(parsed.courses[0].weeks.len(), 15);
    }

    #[test]
    fn test_04_bot_manifest_security() {
        let valid = parse_bot_ui_manifest(
            r#"[OMNIHUB_BOT_UI] {"name":"OmniMusic","view_url":"http://127.0.0.1:18790/view","mini_url":"http://127.0.0.1:18790/mini","chat_api":"http://127.0.0.1:18790/api/chat","supports_queue":true}"#,
        );
        assert!(valid.is_some());
        let m = valid.unwrap();
        assert_eq!(m.view_url, "http://127.0.0.1:18790/view");
        assert!(m.supports_queue);

        // Must reject non-localhost URLs (SSRF / phishing protection)
        assert!(parse_bot_ui_manifest(
            r#"[OMNIHUB_BOT_UI] {"view_url":"https://evil.example/view"}"#
        )
        .is_none());
        assert!(parse_bot_ui_manifest(
            r#"[OMNIHUB_BOT_UI] {"view_url":"http://127.0.0.1:18790/view","chat_api":"https://evil.example/chat"}"#
        )
        .is_none());
    }

    #[test]
    fn test_05_telegram_links_range_and_filename_sanitizer() {
        use crate::server::telegram::links::{
            parse_range_header, parse_telegram_links, sanitize_windows_name, ChatRef,
        };

        let (parsed, errs) = parse_telegram_links(
            "https://t.me/mychannel/10-12 t.me/c/1234567890/42/99?single invalid.com/1",
            200,
        );
        assert_eq!(parsed.len(), 2);
        assert_eq!(errs.len(), 1);
        assert_eq!(parsed[0].chat_ref, ChatRef::Public("mychannel".to_string()));
        assert_eq!(parsed[0].message_ids, vec![10, 11, 12]);
        assert_eq!(parsed[1].chat_ref, ChatRef::Private(1234567890));
        assert_eq!(parsed[1].message_ids, vec![99]);
        assert!(parsed[1].single);

        assert_eq!(parse_range_header("bytes=0-499", 1000), Some((0, 499)));
        assert_eq!(parse_range_header("bytes=500-", 1000), Some((500, 999)));
        assert_eq!(parse_range_header("bytes=-200", 1000), Some((800, 999)));
        assert_eq!(parse_range_header("bytes=2000-2500", 1000), None);

        assert_eq!(sanitize_windows_name("CON", "fb"), "_CON");
        assert_eq!(sanitize_windows_name("a:b*c?d.mp4", "fb"), "a_b_c_d.mp4");
    }

    #[test]
    fn test_06_bot_pyinstaller_stub_guard() {
        use crate::server::bots::{build_bot_command, BotEntry};
        let stub_dir = std::env::temp_dir()
            .join("omnihub_test_bot")
            .join("build")
            .join("pyinstaller")
            .join("demo");
        let _ = std::fs::create_dir_all(&stub_dir);
        let stub_exe = stub_dir.join("Demo.exe");
        std::fs::write(&stub_exe, b"stub").unwrap();
        let entry = BotEntry {
            id: "b1".into(),
            name: "Demo".into(),
            path: stub_exe.to_string_lossy().to_string(),
            args: String::new(),
            cwd: String::new(),
            auto_start: false,
        };
        let res = build_bot_command(&entry);
        let _ = std::fs::remove_dir_all(std::env::temp_dir().join("omnihub_test_bot"));
        assert!(res.is_err(), "Should reject build\\pyinstaller\\*.exe stubs");
        let err = res.unwrap_err();
        assert!(
            err.contains("build\\pyinstaller") && err.contains("_internal"),
            "Error should explain missing _internal: {}",
            err
        );
    }

    #[test]
    fn test_07_telegram_64bit_range_align_and_stripped_jpeg() {
        use crate::server::telegram::stream_io::{
            align_mtproto_range, reconstruct_stripped_jpeg, MTPROTO_CHUNK_SIZE,
        };

        // 2.7 GB video moov-at-end Range request (> i32::MAX = 2,147,483,647)
        let start_27gb: u64 = 2_890_123_456;
        let end_27gb: u64 = 2_899_102_923;
        let plan = align_mtproto_range(start_27gb, end_27gb, MTPROTO_CHUNK_SIZE);
        assert_eq!(plan.aligned_start % MTPROTO_CHUNK_SIZE, 0, "Offset MUST be multiple of 512KB");
        assert!(plan.aligned_start <= start_27gb);
        assert_eq!(plan.aligned_start + plan.initial_drop as u64, start_27gb);
        assert_eq!(plan.want_len, end_27gb - start_27gb + 1);
        assert!(plan.total_chunks >= 18);

        // 4.2 GB arbitrary unbuffered seek
        let start_42gb: u64 = 4_500_000_123;
        let end_42gb: u64 = 4_501_048_575;
        let plan4 = align_mtproto_range(start_42gb, end_42gb, MTPROTO_CHUNK_SIZE);
        assert_eq!(plan4.aligned_start % MTPROTO_CHUNK_SIZE, 0);
        assert_eq!(plan4.aligned_start + plan4.initial_drop as u64, start_42gb);

        // Stripped JPEG thumbnail reconstruction
        let jpg = reconstruct_stripped_jpeg(&[0x01, 40, 22, 0xAB, 0xCD]).expect("valid stripped jpeg");
        assert_eq!(&jpg[..2], &[0xFF, 0xD8]); // SOI
        assert_eq!(&jpg[jpg.len() - 2..], &[0xFF, 0xD9]); // EOI
        assert_eq!(jpg[164], 40);
        assert_eq!(jpg[166], 22);
        assert!(reconstruct_stripped_jpeg(&[0x00, 1, 2]).is_none());
    }

    #[test]
    fn test_08_lnkscan_video_detect_junk_image_and_br_article() {
        use crate::server::lnkscan::{
            canonical_image_key, extract_from_html, is_junk_image_url, is_video_platform_url,
            point_in_polygon,
        };

        // 1. Video platform URL detection (including Facebook /share/v/ and /share/r/)
        assert!(is_video_platform_url(
            "www.facebook.com",
            "https://www.facebook.com/share/v/1AS7YkrGig/"
        ));
        assert!(is_video_platform_url(
            "fb.watch",
            "https://fb.watch/abc123/"
        ));
        assert!(is_video_platform_url(
            "www.youtube.com",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        ));
        assert!(!is_video_platform_url(
            "truyenfull.io",
            "https://truyenfull.io/the-gioi-hoan-my/chuong-1/"
        ));

        // 2. Junk image filtering & CDN canonical deduplication
        assert!(is_junk_image_url("https://static.xx.fbcdn.net/rsrc.php/v3/y/r/fb_icon.png"));
        assert!(is_junk_image_url("https://example.com/favicon.ico"));
        assert!(is_junk_image_url("https://example.com/assets/logo-white.svg"));
        assert!(!is_junk_image_url("https://cdn.example.com/gallery/photo_4k.jpg"));
        assert_eq!(
            canonical_image_key("https://cdn.example.com/img/a.jpg?w=400&q=80"),
            canonical_image_key("https://cdn.example.com/img/a.jpg?w=1920&q=100")
        );

        // 3. Vietnamese <br>-separated webnovel article extraction + boilerplate & junk image stripping
        let html = r#"
            <html><head><title>Thế Giới Hoàn Mỹ - Chương 1</title></head>
            <body>
              <nav class="navbar">Trang chủ | Thể loại | Đăng nhập</nav>
              <div class="chapter-c">
                Đêm tối buông xuống đại hoang, ánh trăng bạc chiếu rọi khắp núi rừng hùng vĩ và tiếng thú gầm vang vọng từ xa.<br><br>
                Thạch Thôn nằm nép mình dưới tán cây liễu cháy đen cổ thụ, quanh năm được ánh sáng dịu nhẹ che chở khỏi yêu thú.<br><br>
                Một đứa bé nhỏ tuổi bước ra khỏi nhà gỗ, đôi mắt sáng ngời nhìn về phía chân trời nơi những vì sao lấp lánh rực rỡ.<br><br>
                <img src="https://static.xx.fbcdn.net/rsrc.php/v3/fb_icon.png" width="32" height="32" />
                <img src="https://cdn.example.com/art/thach_thon_hd.jpg" width="1280" height="720" />
                <img src="https://cdn.example.com/art/thach_thon_hd.jpg?w=300" width="300" height="200" />
              </div>
              <div class="comments-section">Bình luận rác không nên lọt vào bài viết.</div>
            </body></html>
        "#;
        let base = url::Url::parse("https://truyenfull.io/the-gioi-hoan-my/chuong-1/").unwrap();
        let entry = extract_from_html("tok1", &base, "truyenfull.io", html, 100, None);
        let art = entry.article.expect("Should extract <br>-separated webnovel article");
        assert!(art.word_count >= 45, "Expected >= 45 words, got {}", art.word_count);
        assert!(art.markdown.contains("Thạch Thôn"), "Markdown missing novel paragraph");
        assert!(!art.markdown.contains("Bình luận rác"), "Boilerplate comment leaked into markdown");
        assert_eq!(entry.photos.len(), 1, "Should drop junk icon & dedup CDN variant: {:?}", entry.photos);
        assert!(entry.photos[0].url.contains("thach_thon_hd.jpg"));
        assert!(entry.photos[0].full_url.contains("/api/lnkscan/media"));
        assert_eq!(entry.photos[0].width, 1280);
        assert_eq!(entry.photos[0].height, 720);

        // 4. Point-in-polygon for freehand lasso selection
        let tri = vec![(0.0, 0.0), (100.0, 0.0), (50.0, 100.0)];
        assert!(point_in_polygon(50.0, 30.0, &tri));
        assert!(!point_in_polygon(95.0, 90.0, &tri));
    }

    #[test]
    fn test_09_lnkscan_pikpak_api_cookies_fullres_and_crop() {
        use crate::server::lnkscan::cdp::{
            format_cookie_header, parse_media_api_json, upgrade_image_url_fullres,
            write_netscape_cookies, CdpCookie,
        };
        use crate::server::lnkscan::crop_image_by_norm_box;
        use image::{DynamicImage, GenericImageView};

        // 1. PikPak share/detail JSON parsing (images + videos, skipping folders)
        let pikpak_json = r#"{
            "files": [
                { "kind": "drive#folder", "name": "Album 2026" },
                {
                    "kind": "drive#file",
                    "name": "wall_4k.jpg",
                    "mime_type": "image/jpeg",
                    "thumbnail_link": "https://cdn.mypikpak.com/thumb/wall.jpg?x-oss-process=image/resize,w_300",
                    "web_content_link": "https://dl.mypikpak.com/orig/wall_4k.jpg?token=abc",
                    "image_media_metadata": { "width": 3840, "height": 2160 }
                },
                {
                    "kind": "drive#file",
                    "name": "demo_clip.mp4",
                    "mime_type": "video/mp4",
                    "thumbnail_link": "https://cdn.mypikpak.com/thumb/clip.jpg",
                    "web_content_link": "https://dl.mypikpak.com/orig/demo_clip.mp4",
                    "video_media_metadata": { "width": 1920, "height": 1080, "duration": 125000 },
                    "medias": [
                        { "link": { "url": "https://dl.mypikpak.com/sd/demo_720.mp4" }, "video": { "width": 1280, "height": 720, "duration": 125 } },
                        { "link": { "url": "https://dl.mypikpak.com/hd/demo_1080.mp4" }, "video": { "width": 1920, "height": 1080, "duration": 125 } }
                    ]
                }
            ]
        }"#;
        let (imgs, vids) =
            parse_media_api_json("https://api-drive.mypikpak.com/drive/v1/share/detail", pikpak_json);
        assert_eq!(imgs.len(), 1);
        assert_eq!(imgs[0].url, "https://dl.mypikpak.com/orig/wall_4k.jpg?token=abc");
        assert_eq!((imgs[0].width, imgs[0].height), (3840, 2160));
        assert_eq!(imgs[0].alt, "wall_4k.jpg");

        assert_eq!(vids.len(), 1);
        assert_eq!(vids[0].url, "https://dl.mypikpak.com/sd/demo_720.mp4");
        assert_eq!(vids[0].hd_url, "https://dl.mypikpak.com/hd/demo_1080.mp4");
        assert_eq!(vids[0].duration, Some(125.0));

        // 2. Full-res URL upgrades
        assert_eq!(
            upgrade_image_url_fullres("https://cdn.mypikpak.com/a.jpg?x-oss-process=image/resize,w_300&sig=1"),
            "https://cdn.mypikpak.com/a.jpg?sig=1"
        );
        assert_eq!(
            upgrade_image_url_fullres("https://pbs.twimg.com/media/AbC?format=jpg&name=small"),
            "https://pbs.twimg.com/media/AbC?format=jpg&name=orig"
        );
        assert_eq!(
            upgrade_image_url_fullres("https://blog.example.com/wp-content/pic-300x200.jpg"),
            "https://blog.example.com/wp-content/pic.jpg"
        );

        // 3. Session cookie header matching & Netscape export
        let cookies = vec![
            CdpCookie {
                name: "sid".into(),
                value: "secret123".into(),
                domain: ".mypikpak.com".into(),
                path: "/".into(),
                secure: true,
                http_only: true,
                expires: 2_000_000_000.0,
            },
            CdpCookie {
                name: "other".into(),
                value: "nope".into(),
                domain: "other.org".into(),
                path: "/".into(),
                secure: false,
                http_only: false,
                expires: 0.0,
            },
        ];
        assert_eq!(
            format_cookie_header(&cookies, "https://dl.mypikpak.com/orig/wall_4k.jpg"),
            Some("sid=secret123".to_string())
        );
        let tmp_ck = std::env::temp_dir().join("omnihub_test_netscape_ck.txt");
        write_netscape_cookies(&cookies, &tmp_ck).unwrap();
        let ck_txt = std::fs::read_to_string(&tmp_ck).unwrap();
        let _ = std::fs::remove_file(&tmp_ck);
        assert!(ck_txt.contains(".mypikpak.com\tTRUE\t/\tTRUE\t2000000000\tsid\tsecret123"));

        // 4. Normalized crop_box PNG cropping
        let img = DynamicImage::new_rgb8(400, 400);
        let cropped = crop_image_by_norm_box(&img, [0.25, 0.5, 0.75, 1.0]);
        assert_eq!(cropped.dimensions(), (200, 200));
    }

    #[test]
    fn test_10_lnkscan_pikpak_file_info_fullres_and_login_hint() {
        use crate::server::lnkscan::cdp::parse_media_api_json;
        use crate::server::lnkscan::{compute_needs_login_hint, LnkPhotoItem};

        // 1. PikPak share/detail with empty web_content_link -> marks is_thumbnail_only = true & keeps file_id
        let share_list_json = r#"{
            "files": [
                {
                    "id": "FILE_4K_001",
                    "kind": "drive#file",
                    "name": "photo_4k.png",
                    "mime_type": "image/png",
                    "thumbnail_link": "https://thumb.mypikpak.com/small/photo_4k.png?x-oss-process=image/resize,w_320",
                    "web_content_link": ""
                }
            ]
        }"#;
        let (imgs, _) = parse_media_api_json(
            "https://api-drive.mypikpak.com/drive/v1/share/detail?share_id=S1",
            share_list_json,
        );
        assert_eq!(imgs.len(), 1);
        assert_eq!(imgs[0].file_id, "FILE_4K_001");
        assert!(imgs[0].is_thumbnail_only, "Missing web_content_link MUST be flagged as thumbnail-only");

        // 2. When only thumbnails returned (or unauthenticated on PikPak), login hint MUST be true
        let low_photos = vec![LnkPhotoItem {
            index: 0,
            url: imgs[0].url.clone(),
            alt: "photo_4k.png".into(),
            width: 320,
            height: 240,
            ..Default::default()
        }];
        assert!(compute_needs_login_hint("mypikpak.com", "https://mypikpak.com/s/S1", &low_photos, false, true));
        assert!(compute_needs_login_hint("example.org", "https://example.org/gallery", &low_photos, false, false));

        // 3. Once logged-in & 4K web_content_link resolved, login hint MUST clear
        let hd_photos = vec![LnkPhotoItem {
            index: 0,
            url: "https://dl.mypikpak.com/orig/photo_4k.png".into(),
            alt: "photo_4k.png".into(),
            width: 3840,
            height: 2160,
            ..Default::default()
        }];
        assert!(!compute_needs_login_hint("mypikpak.com", "https://mypikpak.com/s/S1", &hd_photos, true, false));
        assert!(!compute_needs_login_hint("example.org", "https://example.org/gallery", &hd_photos, false, false));
    }

    #[test]
    fn test_11_lnkscan_disk_cache_write_read_and_cleanup() {
        use crate::server::lnkscan::{
            disk_cache_exists, disk_cache_list_indices, disk_cache_read, disk_cache_remove_token,
            disk_cache_write,
        };
        let root = std::env::temp_dir().join(format!(
            "omnihub_test_disk_cache_{}",
            uuid::Uuid::new_v4().simple()
        ));
        let tok = "tok_prefetch_99";
        assert!(!disk_cache_exists(&root, tok, 0));

        // Atomic write & read back with exact MIME
        let sample_png = vec![0x89, b'P', b'N', b'G', 1, 2, 3, 4];
        disk_cache_write(&root, tok, 0, &sample_png, "image/png").unwrap();
        disk_cache_write(&root, tok, 5, &[0xFF, 0xD8, 0xFF], "image/jpeg").unwrap();
        assert!(disk_cache_exists(&root, tok, 0));
        assert_eq!(disk_cache_list_indices(&root, tok), vec![0, 5]);

        let (bytes, mime) = disk_cache_read(&root, tok, 0).expect("disk cache hit");
        assert_eq!(bytes, sample_png);
        assert_eq!(mime, "image/png");

        // Cleanup single token removes all its cached files cleanly
        disk_cache_remove_token(&root, tok);
        assert!(!disk_cache_exists(&root, tok, 0));
        assert!(disk_cache_list_indices(&root, tok).is_empty());
        let _ = std::fs::remove_dir_all(&root);
    }
}

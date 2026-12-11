"""Recorder parsing, matching and capture bookkeeping (no browser, no network)."""
import os
import sys
import tempfile
from datetime import date
from pathlib import Path

os.environ.setdefault("CONFIG_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import recorder as r  # noqa: E402


def runs(t):
    return {"runs": [{"text": t}]}


def compact(label, versions, start=None, length="21:45"):
    """An unpluggedCompactVideoRenderer shaped like YouTube TV's."""
    cv = {"primaryText": runs(label),
          "badge": {"unpluggedTextBadgeRenderer": {"label": runs(length), "type": "COUNTER"}},
          "navigationEndpoint": {"watchEndpoint": {"videoId": versions[0][1], "params": "P", "playerParams": "PP"}},
          "videoVersionList": {"unpluggedVideoVersionListRenderer": {"contents": [
              {"unpluggedCompactVideoVersionRenderer": {
                  "available": True,
                  "versionBadges": [{"unpluggedTextBadgeRenderer": {"label": runs(kind), "type": "VIDEO_VERSION"}}],
                  "primaryText": runs("HGTV • TV-G • 7h ago"),
                  "secondaryText": runs(f"{mins} min • Expires Jan 1, 2036"),
                  "navigationEndpoint": {"watchEndpoint": {"videoId": vid, "params": f"p{vid}",
                                                           "playerParams": f"pp{vid}"}}}}
              for kind, vid, mins in versions]}}}
    if start:
        cv["startTimeSeconds"] = str(start)
    return {"unpluggedCompactVideoRenderer": cv}


def test_parse_episode_se_and_versions():
    ep = r.parse_episode(compact("S211 E12 • Brisbane Bound: From Scrubs to Sunshine",
                                 [("VOD", "Ry8gCW", 21)])["unpluggedCompactVideoRenderer"])
    assert (ep["season"], ep["episode"]) == (211, 12)
    assert ep["title"] == "Brisbane Bound: From Scrubs to Sunshine"
    assert ep["length"] == 21 * 60 + 45
    assert ep["versions"][0]["kind"] == "vod" and ep["versions"][0]["minutes"] == 21
    assert r.watch_url(ep["versions"][0]) == "https://tv.youtube.com/watch/Ry8gCW?vpp=ppRy8gCW&vp=pRy8gCW"


def test_parse_episode_daily_label():
    ep = r.parse_episode(compact("Dec 10 • The Daily Show", [("DVR", "QYJ", 36), ("VOD", "wNo", 24)],
                                 start=1796972400)["unpluggedCompactVideoRenderer"], today=date(2026, 12, 11))
    assert ep["date"] == "2026-12-10"
    assert [v["kind"] for v in ep["versions"]] == ["dvr", "vod"]
    assert r.pick_version(ep, "vod")["videoId"] == "wNo"
    assert r.pick_version(ep, "dvr")["videoId"] == "QYJ"
    # a January label seen in early January is this year; a December label then is last year
    assert r.label_date("Dec", "30", None, today=date(2027, 1, 2)) == date(2026, 12, 30)


def test_parse_show_pairs_seasons_with_continuations():
    data = {"contents": [
        {"unpluggedContentDetailsHeaderRenderer": {"title": runs("House Hunters International"),
                                                    "subscribeButton": {"dvrButtonRenderer": {"dvrOn": False}}}},
        compact("S211 E12 • Brisbane Bound", [("VOD", "a1", 21)]),
        {"dropdownRenderer": {"entries": [{"dropdownItemRenderer": {"label": runs("Season 210")}},
                                          {"dropdownItemRenderer": {"label": runs("Season 211")}},
                                          {"dropdownItemRenderer": {"label": runs("Extras")}}]}},
        {"sections": [
            {"unpluggedSelectableSectionContentsRenderer": {"contents": [{"shelfRenderer": {"content": {
                "verticalListRenderer": {"continuations": [{"nextContinuationData": {"continuation": "C210"}}]}}}}]}},
            {"unpluggedSelectableSectionContentsRenderer": {"contents": [{"shelfRenderer": {"content": {
                "verticalListRenderer": {"continuations": [{"nextContinuationData": {"continuation": "C211"}}]}}}}]}},
            {"unpluggedSelectableSectionContentsRenderer": {"contents": []}},
        ]},
    ]}
    show = r.parse_show(data)
    assert show["title"] == "House Hunters International"
    assert show["in_library"] is False
    assert [(s["number"], s["continuation"]) for s in show["seasons"]] == [(210, "C210"), (211, "C211"), (None, None)]
    assert len(show["episodes"]) == 1


def test_pick_show_and_search():
    data = {"contents": [
        {"unpluggedSearchOneboxRenderer": {"title": runs("SpongeBob SquarePants"),
                                           "navigationEndpoint": {"browseEndpoint": {"browseId": "UCsponge"}}}},
        {"unpluggedBrowseItemRenderer": {"contentType": "SHOW", "primaryText": runs("The Patrick Star Show"),
                                         "navigationEndpoint": {"browseEndpoint": {"browseId": "UCpatrick"}}}},
    ]}
    res = r.parse_search(data)
    assert r.pick_show({"title": "SpongeBob SquarePants"}, res) == "UCsponge"
    assert r.pick_show({"title": "The Patrick Star Show (2021)"}, res) == "UCpatrick"
    assert r.pick_show({"title": "Connections"}, res) is None


def test_match_standard_by_title_not_numbers():
    entries = [r.parse_episode(compact(lab, [("VOD", vid, 21)])["unpluggedCompactVideoRenderer"]) for lab, vid in [
        ("S211 E12 • Brisbane Bound: From Scrubs to Sunshine", "a"),
        ("S211 E11 • Mama or Me in Salento, Italy", "b"),
        ("S45 E7 • Brisbane Bound: Lifestyles of the Young and the Trendy", "c")]]
    series = {"seriesType": "standard"}
    ep = {"title": "Brisbane Bound: From Scrubs to Sunshine", "seasonNumber": 211, "episodeNumber": 4}
    assert r.match_episode(ep, series, entries)["versions"][0]["videoId"] == "a"
    ep2 = {"title": "Mama or Me in Salento Italy", "seasonNumber": 211, "episodeNumber": 10}   # punctuation differs
    assert r.match_episode(ep2, series, entries)["versions"][0]["videoId"] == "b"
    ep3 = {"title": "Brisbane Bound: Something Else Entirely", "seasonNumber": 1, "episodeNumber": 1}
    assert r.match_episode(ep3, series, entries) is None
    generic = [r.parse_episode(compact("S2 E5 • Episode 5", [("DVR", "g", 22)])["unpluggedCompactVideoRenderer"])]
    assert r.match_episode({"title": "Episode 5", "seasonNumber": 2, "episodeNumber": 5}, series, generic)
    assert r.match_episode({"title": "Episode 5", "seasonNumber": 3, "episodeNumber": 5}, series, generic) is None


def test_match_daily_by_date():
    entries = [r.parse_episode(compact(lab, [("DVR", vid, 36)])["unpluggedCompactVideoRenderer"], today=date(2026, 12, 11))
               for lab, vid in [("Dec 10 • The Daily Show", "d10"), ("Dec 9 • The Daily Show", "d9")]]
    series = {"seriesType": "daily"}
    assert r.match_episode({"airDate": "2026-12-09", "title": "Guest"}, series, entries)["versions"][0]["videoId"] == "d9"
    assert r.match_episode({"airDate": "2026-12-08", "title": "Guest"}, series, entries) is None


def test_timeline_cuts_ad_break():
    tl = r.Timeline()
    tl.mark(True, 100.0)        # content starts
    tl.mark(False, 200.0)       # ad
    tl.mark(True, 260.0)        # content again
    assert not tl.keep(100.5)                  # inside LEAD
    assert tl.keep(150.0)
    assert not tl.keep(199.9)                  # inside TRAIL before the ad
    assert not tl.keep(230.0)                  # ad
    assert tl.keep(262.0)
    assert abs(tl.content_seconds(300.0) - ((200 - r.TRAIL - 100 - r.LEAD) + (300 - r.TRAIL - 260 - r.LEAD))) < 1e-6


def test_segment_writer_syncs_and_splits():
    d = Path(tempfile.mkdtemp())
    w = r.SegmentWriter(d)
    pkt = bytes([0x47]) + bytes(187)
    w.feed(b"\x01\x02\x03" + pkt * 5, True)       # joined mid-packet: leading junk dropped
    w.feed(pkt * 2, False)                         # gap closes the segment
    w.feed(pkt * 3, True)
    w.close()
    sizes = [p.stat().st_size for p in sorted(d.glob("seg*.ts"))]
    assert len(sizes) == 2 and all(s % 188 == 0 for s in sizes), sizes
    assert sizes[1] == 3 * 188


def test_daily_cap():
    vod = {"kind": "vod", "minutes": 21}
    dvr = {"kind": "dvr", "minutes": 36}
    assert abs(r.estimate_seconds({"length": 1305}, vod) - 1305 * 1.3) < 1e-6
    assert r.estimate_seconds({"length": None}, dvr) == 36 * 60
    assert r.cap_allows(0, 1700, cap_hours=4)
    assert r.cap_allows(4 * 3600 - 1700, 1700, cap_hours=4)
    assert not r.cap_allows(4 * 3600 - 1699, 1700, cap_hours=4)
    assert r.cap_allows(10 ** 6, 1700, cap_hours=0)          # 0 = no cap


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
            n += 1
    print(f"{n} recorder tests passed")

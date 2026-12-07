from unittest import mock

from tauon.t_modules import t_art_catalogue as cat


def test_normalise_strips_edition_markers():
	assert cat.normalise("OK Computer (Collector's Edition)") == "ok computer"
	assert cat.normalise("Halcyon - Single") == "halcyon"
	assert cat.normalise("Blue Lines - 2012 Remastered Version") == "blue lines"
	assert cat.normalise("The Beatles") == "beatles"
	assert cat.normalise("Simon & Garfunkel") == cat.normalise("Simon and Garfunkel")
	assert cat.normalise("[Untitled]") == "untitled"
	assert cat.normalise("Pulp Fiction (Music From The Motion Picture)") == "pulp fiction music from the motion picture"
	assert cat.strip_edition("Sempiternal (Expanded Edition)") == "Sempiternal"
	assert cat.normalise("ハチミツ") == "ハチミツ"


def test_names_match():
	assert cat.names_match("Radiohead", "OK Computer", "Radiohead", "OK Computer OKNOTOK 1997 2017") is False
	assert cat.names_match("Radiohead", "OK Computer", "Radiohead", "OK Computer (Remastered)")
	assert cat.names_match("Daft Punk feat. Pharrell", "Random Access Memories", "Daft Punk", "Random Access Memories")
	assert cat.names_match("Radiohead", "OK Computer", "Coldplay", "OK Computer") is False
	assert cat.names_match("Radiohead", "Pablo Honey", None, "Pablo Honey") is False
	# Brackets that aren't edition markers name a different release
	assert cat.names_match(
		"Various Artists", "Pulp Fiction (Music From The Motion Picture)",
		"Various Artists", "Pulp Fiction (Selected By Acid Trooper)") is False


def test_pick_prefers_exact_title():
	candidates = [
		("Radiohead", "OK Computer OKNOTOK 1997 2017", "https://a"),
		("Radiohead", "OK Computer (Remastered)", "https://b"),
		("Radiohead", "OK Computer", "https://c"),
	]
	assert cat.pick("Radiohead", "OK Computer", candidates) == "https://c"
	assert cat.pick("Radiohead", "OK Computer", candidates[:2]) == "https://b"
	assert cat.pick("Radiohead", "OK Computer", [("Radiohead", "OK Computer", "http://insecure")]) is None


BOTH = {"deezer", "itunes"}


def services(deezer: mock.Mock, itunes: mock.Mock) -> tuple:
	return (("deezer", "Deezer", deezer), ("itunes", "iTunes", itunes))


def test_find_caches_hits_and_misses():
	catalogue = cat.ArtCatalogue("test")
	deezer = mock.Mock(return_value=None)
	itunes = mock.Mock(return_value="https://example/600x600bb.jpg")
	with mock.patch.object(cat, "SERVICES", services(deezer, itunes)):
		assert catalogue.find("A", "B", BOTH) == "https://example/600x600bb.jpg"
		assert catalogue.find("A", "B (Deluxe)", BOTH) == "https://example/600x600bb.jpg"
		itunes.return_value = None
		assert catalogue.find("C", "D", BOTH) is None
		assert catalogue.find("C", "D", BOTH) is None
	assert deezer.call_count == 2
	assert itunes.call_count == 2


def test_find_only_asks_enabled_services():
	catalogue = cat.ArtCatalogue("test")
	deezer = mock.Mock(return_value="https://deezer/cover.jpg")
	itunes = mock.Mock(return_value="https://itunes/600x600bb.jpg")
	with mock.patch.object(cat, "SERVICES", services(deezer, itunes)):
		assert catalogue.find("A", "B", set()) is None
		assert catalogue.find("A", "B", {"itunes"}) == "https://itunes/600x600bb.jpg"
		assert deezer.call_count == 0
		assert catalogue.find("A", "B", BOTH) == "https://deezer/cover.jpg"
		# A cached Deezer hit isn't served once Deezer is off
		assert catalogue.find("A", "B", {"itunes"}) == "https://itunes/600x600bb.jpg"
	assert deezer.call_count == 1
	assert itunes.call_count == 1


def test_failed_service_is_retried_later():
	catalogue = cat.ArtCatalogue("test")
	deezer = mock.Mock(side_effect=cat.LookupFailedError("quota"))
	itunes = mock.Mock(return_value=None)
	with mock.patch.object(cat, "SERVICES", services(deezer, itunes)):
		assert catalogue.find("A", "B", BOTH) is None
		# Deezer is in backoff; the iTunes miss is cached
		assert catalogue.find("A", "B", BOTH) is None
		assert deezer.call_count == 1
		assert itunes.call_count == 1
		catalogue.failed_at["deezer"] -= cat.BACKOFF_S + 1
		deezer.side_effect = None
		deezer.return_value = "https://deezer/cover.jpg"
		assert catalogue.find("A", "B", BOTH) == "https://deezer/cover.jpg"


def test_album_art_url_order():
	from types import SimpleNamespace

	from tauon.t_modules.t_main import Tauon

	def run(caa: str | None, catalogue: str | None, mb: bool = True, dz: bool = True, it: bool = True, **mbids) -> tuple[str | None, list]:
		calls = []
		fake = SimpleNamespace(
			prefs=SimpleNamespace(discord_art_musicbrainz=mb, discord_art_deezer=dz, discord_art_itunes=it),
			art_catalogue=SimpleNamespace(find=lambda _a, _b, svc: calls.append(("catalogue", sorted(svc))) or catalogue),
			caa_art_url=lambda _a, _b, rid, gid: calls.append(("caa", rid, gid)) or caa,
		)
		tr = SimpleNamespace(
			album="Album", album_artist="", artist="Artist",
			musicbrainz_albumid=mbids.get("rid"), musicbrainz_releasegroupid=mbids.get("gid"))
		return Tauon.get_album_art_url(fake, tr), calls

	both = ("catalogue", ["deezer", "itunes"])
	# Tagged MBID wins
	assert run("caa", "cat", rid="r1") == ("caa", [("caa", "r1", None)])
	# Tagged MBID without CAA art falls to the catalogue, not a name search
	assert run(None, None, rid="r1") == (None, [("caa", "r1", None), both])
	# Untagged: catalogue first, MusicBrainz name search last
	assert run("caa", "cat") == ("cat", [both])
	assert run("caa", None) == ("caa", [both, ("caa", None, None)])
	# Switches
	assert run("caa", "cat", mb=False, dz=False, it=False, rid="r1") == (None, [])
	assert run("caa", "cat", mb=False, rid="r1") == ("cat", [both])
	assert run("caa", None, dz=False) == ("caa", [("catalogue", ["itunes"]), ("caa", None, None)])
	assert run("caa", "cat", dz=False, it=False) == ("caa", [("caa", None, None)])

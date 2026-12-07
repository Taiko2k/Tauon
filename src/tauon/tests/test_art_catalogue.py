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


def test_find_caches_hits_and_misses():
	catalogue = cat.ArtCatalogue("test")
	deezer = mock.Mock(return_value=None)
	itunes = mock.Mock(return_value="https://example/600x600bb.jpg")
	with mock.patch.object(cat, "SERVICES", (("Deezer", deezer), ("iTunes", itunes))):
		assert catalogue.find("A", "B") == "https://example/600x600bb.jpg"
		assert catalogue.find("A", "B (Deluxe)") == "https://example/600x600bb.jpg"
		itunes.return_value = None
		assert catalogue.find("C", "D") is None
		assert catalogue.find("C", "D") is None
	assert deezer.call_count == 2
	assert itunes.call_count == 2


def test_failed_service_is_retried_later():
	catalogue = cat.ArtCatalogue("test")
	deezer = mock.Mock(side_effect=cat.LookupFailedError("quota"))
	itunes = mock.Mock(return_value=None)
	with mock.patch.object(cat, "SERVICES", (("Deezer", deezer), ("iTunes", itunes))):
		assert catalogue.find("A", "B") is None
		# Not cached as a miss, but Deezer is in backoff
		assert catalogue.find("A", "B") is None
		assert deezer.call_count == 1
		assert itunes.call_count == 2
		catalogue.failed_at["Deezer"] -= cat.BACKOFF_S + 1
		deezer.side_effect = None
		deezer.return_value = "https://deezer/cover.jpg"
		assert catalogue.find("A", "B") == "https://deezer/cover.jpg"


def test_album_art_url_order():
	from types import SimpleNamespace

	from tauon.t_modules.t_main import Tauon

	def run(caa: str | None, catalogue: str | None, **mbids) -> tuple[str | None, list]:
		calls = []
		fake = SimpleNamespace(
			art_catalogue=SimpleNamespace(find=lambda a, b: calls.append("catalogue") or catalogue),
			caa_art_url=lambda a, b, rid, gid: calls.append(("caa", rid, gid)) or caa,
		)
		tr = SimpleNamespace(
			album="Album", album_artist="", artist="Artist",
			musicbrainz_albumid=mbids.get("rid"), musicbrainz_releasegroupid=mbids.get("gid"))
		return Tauon.get_album_art_url(fake, tr), calls

	# Tagged MBID wins
	assert run("caa", "cat", rid="r1") == ("caa", [("caa", "r1", None)])
	# Tagged MBID without CAA art falls to the catalogue, not a name search
	assert run(None, None, rid="r1") == (None, [("caa", "r1", None), "catalogue"])
	# Untagged: catalogue first, MusicBrainz name search last
	assert run("caa", "cat") == ("cat", ["catalogue"])
	assert run("caa", None) == ("caa", ["catalogue", ("caa", None, None)])

"""Compile the selected public works locally, without copying author bodies to the desk."""
from pathlib import Path
import argparse
import json
from public_fragment import verified_call, public_work, canonical, sha256


def read(path):
    return json.loads(path.read_bytes())


def checked(world, actor, name):
    item=read(world/"works"/actor/(name+".json"))
    call=verified_call(world,actor,item)
    print(actor,name,call["call_id"],call["response"][:12],flush=True)
    return item


def movie(world, dest):
    from s6_media_movie import render_movie
    from s6_media import validate
    base=checked(world,"B","studies")
    plan=checked(world,"B","frames")
    film=next(s for s in base["studies"] if s["genre"]=="movie")
    source=read(world/"elsewhere.json")
    verified_call(world,"mind",source)
    anchor=sha256(canonical(source))
    shots=[dict(old,marks=new["marks"]) for old,new in zip(film["shots"],plan["shots"],strict=True)]
    spec=dict(film,shots=shots,author_id="B",work_id="B_movie_"+anchor[:12],env_version="v0001",env_event=anchor)
    validate(spec)
    (dest/"evidence").mkdir(parents=True)
    entry,preview,stats,tool=render_movie(spec,dest)
    result=dict(sha256=sha256((dest/entry).read_bytes()),entry=entry,preview=preview,metrics=stats,tool=tool)
    (dest/"readback.json").write_bytes(canonical(result))


def game(world,dest):
    record=public_work(world,"game","original","第一稿")
    record["studioWork"].update(sharedEvent=checked(world,"music","choice")["said"],
                                response=checked(world,"game","revision")["reason"])
    dest.write_bytes(canonical(record))


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("world",type=Path)
    ap.add_argument("action",choices=("movie","game"))
    ap.add_argument("dest",type=Path)
    a=ap.parse_args()
    if a.dest.exists():
        ap.error("output already exists")
    (movie if a.action=="movie" else game)(a.world,a.dest)


def library(folder):
    """The server only loads an opt-in private registry. No account or user input is copied."""
    world=folder/"world"
    entries=[]
    for actor,name,edition in (("A","first","第一稿"),("A","next","第二稿"),("game","original","第一稿")):
        record=public_work(world,actor,name,edition)
        entries.append(dict(record["studioWork"],id=record["id"],actor=actor,title=record["title"],
                            source=record["provenance"]["response"]))
    return entries


def media(folder):
    world=folder/"world"
    invitations=read(world/"invitations.json")
    verified_call(world,"mind",invitations)
    song=checked(world,"music","original")
    score=folder/"score/music.wav"
    film=checked(world,"B","studies")
    frames=checked(world,"B","frames")
    video=folder/"movie/film.mp4"
    assert sha256(video.read_bytes())==read(folder/"movie/readback.json")["sha256"]
    return dict(items=[
        dict(title=film["studies"][0]["title"],author=read(world/"world.json")["B"]["name"],version="第二稿",
             notes=frames["decision"],path=str(video.resolve()),mime="video/mp4",sha256=sha256(video.read_bytes()),
             sharedEvent=read(world/"elsewhere.json")["public_document"],response=film["choice"]),
        dict(title=song["title"],author=invitations["music"]["name"],version="第一稿",
             notes=song["decision"],path=str(score.resolve()),mime="audio/wav",sha256=sha256(score.read_bytes()),
             sharedEvent=checked(world,"game","choice")["said"],response=checked(world,"music","choice")["said"])])

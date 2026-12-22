// Runs in the same pinned OpenStrm image as the scheduled tasks. Never start
// the web server, its cron scheduler or an entire library job in this process.
import {createServer} from 'node:http';
import {DatabaseSync, backup} from 'node:sqlite';
import {timingSafeEqual} from 'node:crypto';
import {readFile, mkdir, mkdtemp, lstat, rename, link, rm} from 'node:fs/promises';
import {posix as path} from 'node:path';
import {planSync} from '/app/backend/dist/services/task/plan.js';
import {extOf, strmContent, toStrmPath} from '/app/backend/dist/services/strm/naming.js';

const db = new DatabaseSync('/source/openstrm.db', {readOnly:true});
// Native download code reads application settings through its own DB singleton.
// Point it at a disposable snapshot, never the live task or account database.
process.env.CONFIG_DIR = await mkdtemp('/tmp/sync-');
await backup(db, process.env.CONFIG_DIR + '/openstrm.db');
const {downloadOrCreateStrm} = await import('/app/backend/dist/services/download/rate-limited.js');
// The 115 download link is bound to the User-Agent used to obtain it.
const agent = JSON.parse(db.prepare("SELECT value FROM settings WHERE key='app.user-agent'").get().value);
const auth = Buffer.from('Bearer ' + process.env.SYNC_TOKEN);
const {OPENLIST_URL, OPENLIST_TOKEN, SYNC_TOKEN} = process.env;
if (!OPENLIST_URL || !OPENLIST_TOKEN || !SYNC_TOKEN) throw Error('Missing sync configuration');
const video = new Set(['.mkv','.mp4','.m4v','.mov','.ts','.m2ts','.webm','.avi','.wmv','.iso','.flv','.rmvb','.m3u8']);
const subs = new Set(['.ass','.ssa','.srt','.sup','.sub','.idx','.vtt']);
const valid = s => typeof s === 'string' && s && s !== '.' && s !== '..' && !/[\\/\x00-\x1f]/.test(s);
function check(ok, reason) { if (!ok) throw Error(reason); }

async function openlist(method, remote) {
  const res = await fetch(OPENLIST_URL + '/api/fs/' + method, {
    method:'POST', headers:{Authorization:OPENLIST_TOKEN, 'Content-Type':'application/json', 'User-Agent':agent},
    body:JSON.stringify({path:remote, ...(method==='list'?{page:1,per_page:0,refresh:true}:{})}),
    signal:AbortSignal.timeout(25000), redirect:'error'
  });
  const json = await res.json();
  check(res.ok && json.code===200 && json.data, 'listing');
  return json.data;
}
async function existing(file) {
  try {return await lstat(file);} catch(e) {if(e.code!=='ENOENT')throw e;return null;}
}
// In v2.33.0 an empty prefix renders a single leading slash. A literal
// '/' on an unpatched installation produces an unusable //115 path.
async function generate(url, file, asStrm) {
  return new Promise((resolve,reject)=>downloadOrCreateStrm(url,file,{
    asStrm, strmPrefix:'', enablePathEncoding:false, idleTimeoutMs:20000
  }).subscribe({error:reject, complete:resolve}));
}

export async function sync({target, files}) {
  check(typeof target==='string' && Array.isArray(files) && files.length>0 && files.length<=1000,'request');
  const [root,...dirs] = target.slice(1).split('/');
  check(target.startsWith('/') && dirs.every(valid) && (root==='Anime' && dirs.length===2 || root==='Film' && dirs.length===1),'target');
  const tasks = db.prepare('SELECT data FROM tasks').all().map(row=>JSON.parse(row.data)).filter(t=>t.targetPath===root);
  const t = tasks[0];
  check(tasks.length===1 && t.originPath==='115/'+root && t.accountType==='openlist' && t.strmType==='local' && t.organize?.mode==='off' && ['','/'].includes(t.strmPrefix) && !t.enablePathEncoding && !t.enable302, 'task');
  check(files.every(f=>valid(f) && (video.has(extOf(f)) || subs.has(extOf(f)))),'files');
  const videos = files.filter(f=>video.has(extOf(f)));
  const names = files.map(f=>video.has(extOf(f))?toStrmPath(f):f);
  check(videos.length && new Set(names).size===files.length,'duplicate');
  check(files.every(f=>video.has(extOf(f)) || videos.some(v=>f.startsWith(v.slice(0,-extOf(v).length)+'.'))),'subtitle');
  let remote='/'+t.originPath, local='/app/data/'+root;
  // OpenList caches every directory, including the ancestors of new shows.
  for(const part of dirs) {
    const listing=await openlist('list',remote);
    check(listing.content?.some(x=>x.name===part && x.is_dir),'directory');
    remote+='/'+part;
    local+='/'+part;
    if(!await existing(local))await mkdir(local,{mode:0o750,recursive:true});
    check((await lstat(local)).isDirectory(),'directory');
  }
  const entries=(await openlist('list',remote)).content || [];
  const sizes=new Map();
  for(const f of files){
    const hits=entries.filter(x=>x.name===f);
    check(hits.length===1 && !hits[0].is_dir && hits[0].size>0,'source');
    sizes.set(f,hits[0].size);
  }
  const ready=[];
  for(const [i,n] of names.entries()){
    const stat=await existing(path.join(local,n));
    if(!stat)continue;
    check(stat.isFile(),'conflict');
    if(subs.has(extOf(n))) {
      check(stat.size===sizes.get(n),'conflict');
    }else{
      const text=(await readFile(path.join(local,n),'utf8')).trim();
      if(text!==strmContent('',remote.slice(1)+'/'+files[i],false)){
        // Repair a replaced video's extension only if the old source is gone.
        check(toStrmPath(text)===remote+'/'+n && video.has(extOf(text)) && !entries.some(x=>x.name===path.basename(text)),'conflict');
        continue;
      }
    }
    ready.push(n);
  }
  const {missing}=planSync(files,ready,video,subs);
  if(missing.length){
    const tmp=await mkdtemp(local+'/.hongyu-');
    try {
      // Finish subtitle transfers before publishing any new playable STRM.
      const order=missing.sort((a,b)=>Number(video.has(extOf(a)))-Number(video.has(extOf(b))));
      for(const f of order){
        const asStrm=video.has(extOf(f)), src=remote+'/'+f;
        const name=asStrm?toStrmPath(f):f;
        const request=asStrm?src.slice(1):(await openlist('get',src)).raw_url;
        check(asStrm || /^https?:\/\//i.test(request),'subtitle');
        await generate(request,path.join(tmp,name),asStrm);
        if(!asStrm)check((await lstat(path.join(tmp,f))).size===sizes.get(f),'subtitle');
      }
      for(const f of order){
        const name=video.has(extOf(f))?toStrmPath(f):f;
        const out=path.join(local,name), temp=path.join(tmp,name);
        if(video.has(extOf(f)))await rename(temp,out);
        else await link(temp,out);
      }
    }finally{await rm(tmp,{recursive:true,force:true});}
  }
  for(const [i,n] of names.entries()){
    const file=path.join(local,n);
    check(subs.has(extOf(n)) ? (await lstat(file)).size===sizes.get(n) :
      (await readFile(file,'utf8')).trim()===remote+'/'+files[i], 'verify');
  }
  return {target, files, written:missing.length};
}

let busy=false;
const reasons=new Set(['task','source','directory','verify','conflict','listing','subtitle','files','target','duplicate','request']);
createServer(async(req,res)=>{
  const reply=(code,data)=>{res.writeHead(code,{'Content-Type':'application/json'});res.end(JSON.stringify(data));};
  const supplied=Buffer.from(req.headers.authorization||'');
  if(req.method!=='POST'||req.url!=='/sync'||supplied.length!==auth.length||!timingSafeEqual(supplied,auth))return reply(404,{});
  if(busy)return reply(409,{error:'busy'});
  busy=true;
  try {
    let buf='';req.setEncoding('utf8');
    for await (const chunk of req){buf+=chunk;check(buf.length<=131072,'request');}
    reply(200,await sync(JSON.parse(buf)));
  }catch(err){reply(422,{error:reasons.has(err.message)?err.message:'transfer'});}
  finally{busy=false;}
}).listen(9092,'0.0.0.0');

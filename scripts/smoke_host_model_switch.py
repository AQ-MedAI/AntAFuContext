"""Real Pi RPC / DSH Agent, isolated local providers and credentials, no paid API."""
import asyncio, json, os, signal, tempfile
from pathlib import Path
from aiohttp import web
from afu_context.local_cli import launch_command

REPO = Path(__file__).resolve().parents[1]

async def run(host):
    with tempfile.TemporaryDirectory(prefix='afu-host-follow-') as folder:
        d=Path(folder); calls=[]; main_payloads={}; affinities={}; child=None
        async def model(req):
            body=await req.json(); text=json.dumps(body.get('messages',[]))
            summary=('Summarize the supplied conversation' in text or 'Summarize the preceding conversation for an assistant continuing this work.' in text or 'Build a reusable, query-independent memory Artifact' in text)
            chosen=body['model']
            if summary:
                main=main_payloads[chosen]
                if host=='pi':
                    assert affinities[chosen] and req.headers.get('x-session-affinity')==affinities[chosen], 'cache session affinity changed'
                original=main['messages']; prefix=body['messages'][:-1]
                shared=min(len(original),len(prefix))
                assert shared > 0 and prefix[:shared] == original[:shared], 'host prefix changed'
                assert body.get('tools') == main.get('tools'), 'host tools changed'
                assert body.get('system') == main.get('system'), 'host system changed'
            else:
                main_payloads[chosen]=body
                affinities[chosen]=req.headers.get('x-session-affinity')
            credential=req.headers.get('Authorization')
            assert credential == 'Bearer fixture-'+chosen[-1]
            applied='AFU-SUMMARY-' in text
            calls.append({'model':chosen,'summary':summary,'applied':applied,'applied_models':[m for m in ['model-a','model-b'] if 'AFU-SUMMARY-'+m in text],'same_auth':True})
            if summary:(d/('ready-'+chosen)).write_text('1')
            answer='AFU-SUMMARY-'+chosen+': BLUEBIRD42' if summary else 'BLUEBIRD42'
            events=[{'id':'fixture','object':'chat.completion.chunk','created':1,'model':chosen,'choices':[{'index':0,'delta':{'role':'assistant','content':answer},'finish_reason':None}]}, {'id':'fixture','object':'chat.completion.chunk','created':1,'model':chosen,'choices':[{'index':0,'delta':{},'finish_reason':'stop'}],'usage':{'prompt_tokens':500,'completion_tokens':10,'total_tokens':510}}]
            return web.Response(text=''.join('data: '+json.dumps(e)+'\n\n' for e in events)+'data: [DONE]\n\n',content_type='text/event-stream')
        app=web.Application();app.router.add_post('/v1/chat/completions',model)
        runner=web.AppRunner(app,access_log=None);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
        url=f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1'
        env={k:v for k,v in os.environ.items() if not k.startswith(('AFU_','OPENAI_','ANTHROPIC_','PI_','DSH_'))}
        env.update(HOME=folder,PI_CODING_AGENT_DIR=folder,DSH_HOME=str(d/'dsh'),AFU_STATE_DIR=str(d/'state'),AFU_CONTEXT_WINDOW='200',AFU_TRIGGER_RATIO='0.0001',AFU_INSTALL_ROOT=str(REPO),NO_PROXY='127.0.0.1,localhost',no_proxy='127.0.0.1,localhost',TERM='dumb',FIXTURE_A='fixture-a',FIXTURE_B='fixture-b')
        prompt='Remember BLUEBIRD42. '+('Preserve the user configuration; work only in the sandbox. '*150)
        direct=os.environ.get('AFU_TEST_AUTOLOAD_CLI')
        if direct:
            env.pop('AFU_INSTALL_ROOT',None)
            env.update(AFU_RUNTIME_DIR=str(d/'cache'),AFU_BUNDLE_DIR=os.environ['AFU_BUNDLE_DIR'])
            import subprocess
            opts=['--profile','headless'] if host=='dsh' else []
            subprocess.run(['node',direct,'install',host,*opts,'--context-window','auto','--ratio','0.0001'],env=env,cwd=d,check=True)
        try:
            if host=='pi':
                (d/'models.json').write_text(json.dumps({'providers':{f'fixture-{k}':{'baseUrl':url,'api':'openai-completions','apiKey':'${FIXTURE_'+k.upper()+'}','models':[{'id':'model-'+k,'contextWindow':200000 if k=='a' else 1000000,'maxTokens':4096,'compat':{'sendSessionAffinityHeaders':True,'sessionAffinityFormat':'openai'}}]} for k in 'ab'}}))
                (d/'settings.json').write_text(json.dumps({'compaction':{'keepRecentTokens':1,'reserveTokens':1}}))
                hostargs=['--mode','rpc','--tools','read','--no-skills','--no-context-files','--provider','fixture-a','--model','model-a']
                if direct:args=['pi',*hostargs]
                else:args,env=launch_command('pi',str(REPO/'node_modules/.bin/pi'),hostargs,env,root=REPO)
                err=(d/'stderr').open('wb')
                child=await asyncio.create_subprocess_exec(*args,env=env,cwd=d,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=err,start_new_session=True)
                async def command(payload,done):
                    child.stdin.write((json.dumps(payload)+'\n').encode());await child.stdin.drain()
                    while True:
                        line=await asyncio.wait_for(child.stdout.readline(),30)
                        if not line:raise RuntimeError('Pi exited')
                        try:e=json.loads(line)
                        except ValueError:continue
                        if done(e):return e
                for k in 'ab':
                    if k=='b':
                        r=await command({'type':'set_model','provider':'fixture-b','modelId':'model-b','id':'switch'},lambda e:e.get('id')=='switch')
                        assert r.get('success') is not False
                    await command({'type':'prompt','message':prompt},lambda e:e.get('type')=='agent_settled')
                    for _ in range(100):
                        if (d/('ready-model-'+k)).exists():break
                        await asyncio.sleep(.1)
                    assert (d/('ready-model-'+k)).exists(), 'No host summary for model '+k
                    await asyncio.sleep(.3)
                    await command({'type':'compact','id':'compact-'+k},lambda e:e.get('id')=='compact-'+k)
                    await command({'type':'prompt','message':'Return the remembered marker.'},lambda e:e.get('type')=='agent_settled')
                child.stdin.close();await asyncio.wait_for(child.wait(),10);err.close()
            else:
                hostroot=Path(os.environ.get('AFU_TEST_DSH_ROOT','/tmp/afu-public-dsh-host'))
                (d/'node_modules').symlink_to(hostroot/'node_modules',target_is_directory=True)
                s=(hostroot/'node_modules/@deepseek-ai/dsh-headless/lib/index.js').read_text()
                s=s.replace('const selection = defaultModel.currentSelection();','const selection = defaultModel.currentSelection();\n const selectionRef={current:selection, assembled:undefined};')
                s=s.replace('installModelSelection(agentCtx, {\n\t\t\t\tcurrent: selection,\n\t\t\t\tassembled: void 0\n\t\t\t});','installModelSelection(agentCtx, selectionRef);')
                a=s.index('\t\tagent.followup(createUserMessage({');b=s.index('\n\t} finally {',a)
                s=s[:a]+'''        for (let turn=0;turn<4;turn++) {
          if(turn===2) selectionRef.current={provider:'fixture-b',model:'model-b'};
          agent.followup(createUserMessage({content:[{type:'text',text:turn%2===0?task:'Return the remembered marker.'}],source:{kind:'user'}}));
          await agent.whenIdle();
          if(turn%2===0) {
            const marker=process.env.AFU_TEST_DIR+'/ready-model-'+(turn===0?'a':'b');
            for(let i=0;i<100&&!existsSync(marker);i++) await new Promise(r=>setTimeout(r,100));
            if(!existsSync(marker)) throw new Error('No host summary');
            await new Promise(r=>setTimeout(r,500));
          }
        }'''+s[b:]
                (d/'runner.mjs').write_text("import {existsSync} from 'node:fs';\n"+s)
                providers={f'fixture-{k}':{'api':'openai-completions','apiKeyEnv':'FIXTURE_'+k.upper(),'baseURL':url,'models':[{'id':'model-'+k,'contextWindow':200000 if k=='a' else 1000000,'maxTokens':4096}]} for k in 'ab'}
                (d/'patch.json').write_text(json.dumps([{'id':'agent-default-model','config':{'provider':'fixture-a','model':'model-a'}},{'id':'llm-pi-ai','config':{'providers':providers}},{'id':'headless-runner','disabled':True},{'insert':[{'id':'afu-test-runner','name':str(d/'runner.mjs'),'config':{'task':prompt}}]},{'id':'session-telemetry-otel','disabled':True}]))
                env.update(AFU_TEST_DIR=folder,PATH=str(hostroot/'node_modules/.bin')+os.pathsep+env['PATH'])
                command=['dsh'] if direct else [str(REPO/'.venv/bin/afu'),'dsh','--context-window','200','--ratio','0.0001','--']
                child=await asyncio.create_subprocess_exec(*command,'--profile','headless','--patch',str(d/'patch.json'),prompt,env=env,cwd=d,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,start_new_session=True)
                out,err=await asyncio.wait_for(child.communicate(),90)
                if len(calls)<4:print(err.decode()[-4500:]);print(out.decode()[-1000:])
            assert child.returncode==0
            for k in 'ab':
                assert any(c['model']=='model-'+k and c['summary'] for c in calls), calls
                assert any(c['model']=='model-'+k and not c['summary'] and 'model-'+k in c['applied_models'] for c in calls),calls
            from afu_context.diagnostics import snapshot
            diagnostics=snapshot(d/'state')
            sessions=[s for s in diagnostics['sessions'] if s['host']==host]
            assert sum(s['requests'] for s in sessions)>=4, diagnostics
            assert sum(s['summaries'] for s in sessions)>=2, diagnostics
            assert sum(s['applications'] for s in sessions)>=2, diagnostics
            print(json.dumps({'host':host,'status':'passed','diagnostics':'requests_ready_and_host_commit_confirmed','calls':calls}),flush=True)
        finally:
            if child and child.returncode is None:os.killpg(child.pid,signal.SIGTERM);await child.wait()
            await runner.cleanup()

async def main():
    for host in os.environ.get('AFU_TEST_HOSTS','pi,dsh').split(','):await run(host)
if __name__=='__main__':asyncio.run(main())

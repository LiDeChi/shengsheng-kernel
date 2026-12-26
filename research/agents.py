"""Participant boundary. No grader, gold, benchmark ID or case index passed in."""
import asyncio
from functools import lru_cache
import json
from pathlib import Path
import subprocess
import tempfile

import httpx
from agents import Agent, ModelSettings, OpenAIChatCompletionsModel, RunConfig, Runner, set_tracing_disabled
from langchain.agents import create_agent
from langchain_openai import ChatOpenAI
from langchain_community.retrievers import BM25Retriever
from openai import AsyncOpenAI

from examples.layers import Evidence, terms, turn
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all

set_tracing_disabled(True)
MODEL = "qwen3-0.6b-q4km"
URL = "http://127.0.0.1:18090/v1"
CAP = 5
SYSTEMS = ("shengsheng","langchain","openai_sdk","pi")


class Local:
    name = MODEL

    def __init__(self):
        self.http = httpx.Client(timeout=90, trust_env=False)

    def complete(self, messages, tools=None):
        # This head makes a single text decision. No surface or upward tool is executed.
        payload = dict(messages=messages, model=self.name, temperature=0, max_tokens=CAP)
        r = self.http.post(URL+'/chat/completions', json=payload).raise_for_status().json()
        self.last = (r['choices'][0]['message']['content'],r['usage']['prompt_tokens'],r['usage']['completion_tokens'])
        return dict(text=self.last[0],prompt_tokens=self.last[1],completion_tokens=self.last[2],tool_calls=[])


def rankers(records):
    """Three standard context policies plus the per-source view. All read the same authorized input."""
    index = Evidence(records)
    lexical = [set(terms(r.text)) for r in records]
    lookup = {r.ref:r for r in records}
    if records:
        bm = BM25Retriever.from_texts([r.text for r in records],preprocess_func=terms,
                                      metadatas=[dict(ref=r.ref) for r in records])
    def rank(name, q, k):
        if not records:
            return []
        if name=="shengsheng":
            return index.select(q,k)
        if name=="openai_sdk":
            return list(records[-k:])
        if name=="langchain":
            bm.k=k
            return [lookup[d.metadata["ref"]] for d in bm.invoke(q)]
        if name=="pi":
            words = set(terms(q))
            scores = [(len(words & w)/max(1,len(words | w)),i) for i,w in enumerate(lexical)]
            return [records[i] for _,i in sorted(scores,reverse=True)[:k]]
        raise KeyError(name)
    return index,rank


class Agents:
    def __init__(self, pi):
        self.local = Local()
        self.lc = ChatOpenAI(api_key="local",model=MODEL,base_url=URL,temperature=0,
                             max_tokens=CAP,max_retries=0,timeout=90, use_responses_api=False)
        self.loop = asyncio.new_event_loop()
        self.client = AsyncOpenAI(api_key="local",base_url=URL,max_retries=0,timeout=90)
        self.chat = OpenAIChatCompletionsModel(MODEL,self.client)
        self.pi = subprocess.Popen(['node',str(pi)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)

    @lru_cache(maxsize=8)
    def chain(self,prompt):
        return create_agent(self.lc,tools=[],system_prompt=prompt)

    def close(self):
        self.pi.stdin.close()
        self.pi.wait(timeout=10)
        self.local.http.close()
        self.loop.run_until_complete(self.client.close())
        self.loop.close()

    def ask(self, name, item, k):
        index,rank = rankers(item.records)
        rows = rank(name,item.query,k)
        prompts = [dict(role='system',content=item.prompt)]
        prompts.extend(dict(role='user',content=r.line()) for r in rows)
        prompts.append(dict(role='user',content=item.query))
        trace={}
        if name=='shengsheng':
            with tempfile.TemporaryDirectory() as root:
                kernel=Kernel(root,self.local,evolve=True)
                kernel.init()
                pointers=index.attach(kernel,item.prompt,rows)
                response=turn(kernel,item.query)
                result=self.local.last
                if response['content']!=result[0]: raise RuntimeError("delivery mismatch")
                replay=replay_all(kernel)
                if replay['failed'] or replay['calls']!=1 or not replay['log_chain_ok']:
                    raise RuntimeError(replay)
                trace=dict(pointers=pointers,replay=replay)
        elif name=='langchain':
            last = self.chain(item.prompt).invoke({'messages':prompts[1:]})['messages'][-1]
            result=last.content,last.usage_metadata['input_tokens'],last.usage_metadata['output_tokens']
        elif name=='openai_sdk':
            agent=Agent(name='participant',instructions=item.prompt,model=self.chat,tools=[],
                        model_settings=ModelSettings(temperature=0,max_tokens=CAP,include_usage=True))
            run=self.loop.run_until_complete(Runner.run(agent,prompts[1:],max_turns=1,
                                               run_config=RunConfig(tracing_disabled=True)))
            usage=run.context_wrapper.usage
            result=run.final_output,usage.input_tokens,usage.output_tokens
        elif name=='pi':
            payload=dict(messages=prompts,id=MODEL,baseUrl=URL,maxTokens=CAP)
            self.pi.stdin.write(json.dumps(payload)+'\n')
            self.pi.stdin.flush()
            result=json.loads(self.pi.stdout.readline())
            if isinstance(result,dict): raise RuntimeError(result)
        else:
            raise KeyError(name)
        if result[2]>CAP or result[1]>4096:
            raise RuntimeError('token cap exceeded')
        return dict(text=result[0],input_tokens=result[1],output_tokens=result[2],
                    refs=[r.ref for r in rows],**trace)

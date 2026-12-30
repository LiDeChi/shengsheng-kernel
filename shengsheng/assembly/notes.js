// 只能选择宿主按项目和用户窗口提供的路径。相同主题可以自行跳过或重排。
const notes = candidates.filter(note => !note.path.endsWith(".idx") && !note.path.endsWith(".jsonl"));
return {notes: notes.sort((a, b) => a.rank - b.rank).map(n => n.path)};

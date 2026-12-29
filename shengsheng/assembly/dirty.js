const changes = view_file("wake/dirty.json");
return changes ? [{role: "user", content: "## 未处理的变动\n" + changes}] : [];

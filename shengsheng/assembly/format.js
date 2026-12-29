const format = JSON.parse(view_file("desk/current.json")).format;
return format ? [{role: "user", content: format}] : [];

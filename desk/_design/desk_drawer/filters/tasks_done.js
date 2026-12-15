function(doc, req) {
    if (doc.type == 'task' && (doc.state == 'done' || doc.state == 'error')) {
        return true;
    }
    return false;
}
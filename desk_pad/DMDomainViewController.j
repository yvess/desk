@import <AppKit/CPViewController.j>
@import <AppKit/CPEvent.j>
@import <AppKit/CPWebView.j>
@import <AppKit/CPOutlineView.j>
@import <AppKit/CPPopover.j>
@import <CouchResource/COViewController.j>
@import "DMDomain.j"
@import "DMTemplate.j"
@import "DMDomainRecordsOutlineController.j"

@implementation DMDomainViewController : COViewController <CPControlTextEditingDelegate>
{
    @outlet              CPButton addRecordButton;
    @outlet              CPPopUpButton recordPopUp;
    @outlet              CPPopUpButton clientsForDomainPopUp;
    @outlet              CPOutlineView domainOutline;
    @outlet              CPPopover popoverDomain;
    @outlet              CPView viewDomainA;
    @outlet              CPView viewDomainAaaa;
    @outlet              CPView viewDomainCname;
    @outlet              CPView viewDomainMx;
    @outlet              CPView viewDomainTxt;
    @outlet              CPView viewDomainSrv;
    @outlet              CPPopUpButton tplForDomainPopUp;
    @outlet              CPButton showTplButton;
    @outlet              CPPopover popoverTpl;
    @outlet              CPWebView webviewTpl;

    CPMutableArray        clients;
    CPMutableArray        domainRecordTemplates @accessors;
    CPMutableDictionary   clientLookup;
    CPMutableDictionary   itemLookup @accessors;
    TNGrowlCenter         growlCenter;
    DMDomain              currentDomain @accessors;
}

- (id)initWithCibName:(CPString) aCibNameOrNil
      bundle: (CPBundle) aCibBundleOrNil
      modelClass: (CPObject) aModelClass
      growlCenter: (TNGrowlCenter) aGrowlCenter
      clients: (CPMutableArray) aClientsArray
      clientLookup: (CPMutableDictionary) aClientLookup
{
    self = [super initWithCibName:aCibNameOrNil bundle:aCibBundleOrNil modelClass:aModelClass growlCenter:aGrowlCenter];
    if (self)
    {
        clients = aClientsArray;
        clientLookup = aClientLookup;
        itemLookup = [self createLookup];
        items = [modelClass allWithParams:@{} withPath:@"/api/domains_by_name"];
        growlCenter = aGrowlCenter;
    }
    return self;
}

- (void)reloadItems
{
    [self setItems:[modelClass allWithParams:@{} withPath:@"/api/domains_by_name"]];
}

- (void)addRecord:(id)sender
{
    var recordType = [recordPopUp titleOfSelectedItem];
    switch (recordType)
    {
    case @"A":
        [self addDomainA];
        break;
    case @"AAAA":
        [self addDomainAaaa];
        break;
    case @"CNAME":
        [self addDomainCname];
        break;
    case @"MX":
        [self addDomainMx];
        break;
    case @"TXT":
        [self addDomainTxt];
        break;
    case @"SRV":
        [self addDomainSrv];
        break;
    case @"CAA":
        [self addDomainCaa];
        break;
    }
}

- (void)addDomainA
{
    [[[[self currentDomain] a] items] addObject:[[DMDomainA alloc]
        initWithJSObject:{ "host": "new", "ip": "0.0.0.0" }] ];
    [[domainOutline delegate] setLookupForDomainEntries];
    [domainOutline reloadData];
}


- (void)addDomainAaaa
{
    [[[[self currentDomain] aaaa] items] addObject:[[DMDomainAaaa alloc]
        initWithJSObject:{ "host": "new", "ipv6": "aaaa:aaaa:aaaa:aaaa::1" }] ];
    [[domainOutline delegate] setLookupForDomainEntries];
    [domainOutline reloadData];
}

- (void)addDomainCname
{
    [[[[self currentDomain] cname] items] addObject:[[DMDomainCname alloc]
        initWithJSObject:{ "alias": "new", "host": "new" }] ];
    [[domainOutline delegate] setLookupForDomainEntries];
    [domainOutline reloadData];
}

- (void)addDomainMx
{
    [[[[self currentDomain] mx] items] addObject:[[DMDomainMx alloc]
        initWithJSObject:{ "host": "new", "priority": 10 }] ];
    [[domainOutline delegate] setLookupForDomainEntries];
    [domainOutline reloadData];
}

- (void)addDomainTxt
{
    [[[[self currentDomain] txt] items] addObject:[[DMDomainTxt alloc]
        initWithJSObject:{ "name": "new", "content": "info" }] ];
    [[domainOutline delegate] setLookupForDomainEntries];
    [domainOutline reloadData];
}

- (void)addDomainSrv
{
    [[[[self currentDomain] srv] items] addObject:[[DMDomainSrv alloc]
        initWithJSObject:{
            "name": "_service._proto.mydomain.com",
            "priority": 1,
            "weight": 100,
            "port": 8080,
            "targethost": "my.server.com" }
        ]];
    [[domainOutline delegate] setLookupForDomainEntries];
    [domainOutline reloadData];
}

- (void)addDomainCaa
{
    [[[[self currentDomain] caa] items] addObject:[[DMDomainCaa alloc]
        initWithJSObject:{
            "name": "@",
            "flag": 0,
            "tag": "issue",
            "value": "letsencrypt.org" }
        ]];
    [[domainOutline delegate] setLookupForDomainEntries];
    [domainOutline reloadData];
}

// The popover view for a CAA record. The other record types have theirs in
// DomainView.cib; this one is built here so the cib does not have to be
// regenerated. The outline controller fills each field by its placeholder.
- (CPView)viewDomainCaa
{
    var view = [[CPView alloc] initWithFrame:CGRectMake(0, 0, 330, 215)],
        rows = [[@"name", @"- \"@\" for main domain name"],
                [@"flag", @"- 0, or 128 for critical"],
                [@"tag", @"- issue, issuewild or iodef"],
                [@"value", @"- e.g. \"letsencrypt.org\""]];
    rows.forEach(function(row, index) {
        var y = 16 + index * 48,
            label = [[CPTextField alloc] initWithFrame:CGRectMake(14, y + 6, 60, 20)],
            field = [CPTextField textFieldWithStringValue:@"" placeholder:row[0] width:230],
            hint = [[CPTextField alloc] initWithFrame:CGRectMake(84, y + 28, 230, 18)];
        // labels with an explicit frame: the popover shows a copy of this
        // view, and a size-to-fit label comes out of the copy empty
        [label setStringValue:row[0]];
        [label setAlignment:CPRightTextAlignment];
        [hint setStringValue:row[1]];
        [field setFrameOrigin:CGPointMake(80, y)];
        [view addSubview:label];
        [view addSubview:field];
        [view addSubview:hint];
    });
    return view;
}

- (void)showTpl:(id)sender
{
    var coId = [[[tplForDomainPopUp selectedItem] representedObject] coId];
    [webviewTpl setMainFrameURL:[CPString stringWithFormat:@"/api/showjson/%@", coId]];
    [popoverTpl setAnimates:NO];
    if (![popoverTpl isShown])
    {
        [[popoverTpl contentViewController] setView:webviewTpl];
        [popoverTpl showRelativeToRect:nil ofView:sender preferredEdge:nil];
    } else {
        [popoverTpl close];
    }
}

- (void)setClientId:(id)sender
{
    var item = [self lastSelectedObject],
        selectedClientId = [[[clientsForDomainPopUp selectedItem] representedObject] coId];
    [item setClientId:selectedClientId];
}

- (void)setSelectedTemplateId:(id)sender
{
    var item = [self lastSelectedObject],
        selectedTemplateId = [[[tplForDomainPopUp selectedItem] representedObject] coId];
    [item setTemplateId:selectedTemplateId];
}

- (void)updateDomainOutline:(id) aItem
{
    [popoverDomain close];
    var clientIndex = [clients indexOfObject:[clientLookup objectForKey:[aItem clientId]]];
    [clientsForDomainPopUp selectItemAtIndex:clientIndex];
    var objectPassingFunction = function(object, index, context) {
        if ([object coId] == [context templateId])
        {
            return true;
        } else {
            return false;
        }
    }
    var templateIndex = [
        domainRecordTemplates indexOfObjectPassingTest:objectPassingFunction
        context:aItem];
    [tplForDomainPopUp selectItemAtIndex:(templateIndex == -1) ? 0 : templateIndex + 1];

    var domainOutlineController = [[DMDomainRecordsOutlineController alloc]
        initWithDomain:aItem
        domainOutline:domainOutline popover:popoverDomain
        viewRecordTypes: @{
            @"DMDomainA":viewDomainA,
            @"DMDomainAaaa":viewDomainAaaa,
            @"DMDomainCname":viewDomainCname,
            @"DMDomainMx":viewDomainMx,
            @"DMDomainTxt":viewDomainTxt,
            @"DMDomainSrv":viewDomainSrv,
            @"DMDomainCaa":[self viewDomainCaa]
        }];
    [domainOutline setDelegate:domainOutlineController];
    [domainOutline setDataSource:domainOutlineController];
    [domainOutline reloadData];
    [self setCurrentDomain:aItem];
}

- (void)observeValueForKeyPath:(CPString) aKeyPath
        ofObject:(id) anObject
        change:(CPDictionary) aChange
        context:(id) aContext
{
    var aItem = [[anObject arrangedObjects] objectAtIndex:[anObject selectionIndex]],
        new_value = [aChange valueForKey:@"CPKeyValueChangeNewKey"],
        old_value = [aChange valueForKey:@"CPKeyValueChangeOldKey"];

    if ([aItem class] == [self modelClass])
    {
        [saveModelButton setTextColor:[CPColor darkGrayColor]];
        [aItem isSelected];
        [self updateDomainOutline:aItem];
    }
}

- (void)awakeFromCib
{
    [window.popovers addObject:popoverDomain];
    [window.popovers addObject:popoverTpl];
}

- (void)viewDidLoad
{
    [super viewDidLoad];

    [clients enumerateObjectsUsingBlock:function(item) {
        [clientsForDomainPopUp addItemWithTitle:[item name]];
        var menuItem = [clientsForDomainPopUp itemWithTitle:[item name]];
        [menuItem setRepresentedObject:item];
    }];
    [clientsForDomainPopUp setTarget:self];
    [clientsForDomainPopUp setAction:@selector(setClientId:)];
    [tplForDomainPopUp addItemWithTitle:@" "];
    [self setDomainRecordTemplates:[DMTemplate all]];
    [[self domainRecordTemplates] enumerateObjectsUsingBlock:function(item) {
        [tplForDomainPopUp addItemWithTitle:[item name]];
        var menuItem = [tplForDomainPopUp itemWithTitle:[item name]];
        [menuItem setRepresentedObject:item];
    }];
    [tplForDomainPopUp setTarget:self];
    [tplForDomainPopUp setAction:@selector(setSelectedTemplateId:)];
    [arrayController addObserver:self forKeyPath:@"selection.domain" options:nil context:@"domain"];
    [[CPNotificationCenter defaultCenter] addObserver:self
        selector:@selector(domainWasRemoved:)
            name:@"DMRemoveTableRow"
          object:nil
    ];
    var last = [self lastSelectedObject];
    if (last != nil)
        [self updateDomainOutline:[self lastSelectedObject]];

    [recordPopUp addItemWithTitle:@"CAA"];
    [recordPopUp selectItemWithTitle:@"A"];
    [addRecordButton setAction:@selector(addRecord:)];
    [addRecordButton setTarget:self];

    [showTplButton setAction:@selector(showTpl:)];
    [showTplButton setTarget:self];
}

- (void)domainWasRemoved:(CPNotification)notification
{
    var domainToDelete = [notification object];
    if ([domainToDelete className] == @"DMDomain")
    {
        domainToDelete.state = @"delete";
        var message = [CPString stringWithFormat:@"domain: %@ \nis scheduled for deletion\n-> SEND ORDER <- for execution", domainToDelete.domain];
        [growlCenter pushNotificationWithTitle:@"deleted" message:message];
    }
}

- (CPString)saveMessage:(id)item {
    return [CPString stringWithFormat:@"%@\n-> SEND ORDER <- for execution", [super saveMessage:item]];
}


- (void)saveModel:(id)sender
{
    var item = [self lastSelectedObject],
        problems = [item problems];

    // PowerDNS refuses these; the order would only fail later
    if ([problems count] > 0)
    {
        var message = [CPString stringWithFormat:@"domain: %@ \nnot saved\n\n%@",
            item.domain, problems.join("\n")];
        [growlCenter pushNotificationWithTitle:@"error" message:message icon:TNGrowlIconError];
        return;
    }

    switch (item.state)
    {
        case @"active":
            [item setState:@"changed"];
            break;
        case @"changed":
            [item setState:@"changed"];
            break;
        case @"new":
            [item setState:@"new"];
            break;
        default:
            [item setState:@"new"];
    }
    [super saveModel:sender];
}

- (void)controlTextDidChange:(CPNotification) aNotification {
    [saveModelButton setTextColor:[CPColor orangeColor]];
}
@end

@import <CouchResource/COResource.j>
@import <CouchResource/COCategories.j>
@import <CouchResource/COItemsParent.j>
@import <CouchResource/COSubItem.j>
@import <Foundation/CPMutableArray.j>


@implementation DMDomainA : COSubItem
{
    CPString host @accessors;
    CPString ip @accessors;
}
- (CPString)objectValueForOutlineColumn:(CPString)aTableColumn
{
    return [CPString stringWithFormat:@"%@ : %@", host, ip];
}
@end

@implementation DMDomainAaaa : COSubItem
{
    CPString host @accessors;
    CPString ipv6 @accessors;
}

- (CPString)objectValueForOutlineColumn:(CPString)aTableColumn
{
    return [CPString stringWithFormat:@"%@ : %@", host, ipv6];
}
@end


@implementation DMDomainCname : COSubItem
{
    CPString alias @accessors;
    CPString host @accessors;
}

- (CPString)objectValueForOutlineColumn:(CPString)aTableColumn
{
  return [CPString stringWithFormat:@"%@ : %@", alias, host];
}
@end


@implementation DMDomainMx : COSubItem
{
    CPString host @accessors;
    CPNumber priority @accessors;
}

- (CPString)objectValueForOutlineColumn:(CPString)aTableColumn
{
  return [CPString stringWithFormat:@"%@ : %@", host, priority];
}
@end

@implementation DMDomainTxt : COSubItem
{
    CPString name @accessors;
    CPString content @accessors;
}

- (CPString)objectValueForOutlineColumn:(CPString)aTableColumn
{
  return [CPString stringWithFormat:@"%@ : %@", name, content];
}
@end

@implementation DMDomainSrv : COSubItem
{
    CPString name @accessors;
    CPNumber priority @accessors;
    CPNumber weight @accessors;
    CPNumber port @accessors;
    CPString targethost @accessors;
}

- (CPString)objectValueForOutlineColumn:(CPString)aTableColumn
{
  return [CPString stringWithFormat:@"%@ : %@", name, targethost];
}
@end

@implementation DMDomainCaa : COSubItem
{
    CPString name @accessors;
    CPNumber flag @accessors;
    CPString tag @accessors;
    CPString value @accessors;
}

- (CPString)objectValueForOutlineColumn:(CPString)aTableColumn
{
  return [CPString stringWithFormat:@"%@ : %@ %@ %@", name, flag, tag, value];
}
@end

@implementation DMDomain : COResource
{
    CPString coId          @accessors;
    CPString coRev         @accessors;
    CPString coAttachments @accessors;
    CPNumber version       @accessors;
    CPString activeRev     @accessors;
    CPString prevActiveRev @accessors;
    CPString state         @accessors;

    CPString domain        @accessors;
    CPString nameservers   @accessors;
    // SOA
    CPString hostmaster    @accessors;
    CPString refresh       @accessors;
    CPString retry         @accessors;
    CPString expire        @accessors;
    CPString ttl           @accessors;

    //CPString client_id   @accessors;
    CPString clientId      @accessors;
    CPString templateId    @accessors;
    COItemsParent a        @accessors(readonly);
    COItemsParent aaaa     @accessors(readonly);
    COItemsParent cname    @accessors(readonly);
    COItemsParent mx       @accessors(readonly);
    COItemsParent txt      @accessors(readonly);
    COItemsParent srv      @accessors(readonly);
    COItemsParent caa      @accessors(readonly);
    // DNSSEC: the switch, and the DS records and public key the foreman copies
    // here once both nameservers sign (read-only in the pad, for the registrar)
    BOOL isDnssec          @accessors;
    COItemsParent dnssecDs @accessors;
    CPString dnssecDnskey  @accessors;
    // isDnssec as CouchDB has it, to notice that it is being switched off
    BOOL savedDnssec       @accessors(readonly);
}

// runs on load, and again after a successful save
- (void)setAttributes:(JSObject)attributes
{
    [super setAttributes:attributes];
    savedDnssec = isDnssec;
}

- (CPString)nameIdentifierString
{
    return @"domain";
}

- (CPString)selectorDestroy
{
    return @"markForDeletion";
}


- (CPString)transformLabel:(CPString) aLabel
{
    return [aLabel uppercaseString];
}

- (CPString)nameservers
{
    if ([self.nameservers className] == @"CPString")
    {
        return self.nameservers;
    } else {
        return [[self.nameservers items] componentsJoinedByString:@", "];
    }
}

- (JSObject)attributes
{
    var a_items = [[self a] items],
        aaaa_items = [[self aaaa] items],
        cname_items = [[self cname] items],
        mx_items = [[self mx] items],
        txt_items = [[self txt] items],
        srv_items = [[self srv] items],
        caa_items = [[self caa] items],
        a_array = [],
        aaaa_array = [],
        cname_array = [],
        mx_array = [],
        txt_array = [],
        srv_array = [],
        caa_array = [];

    function createCompare(sortkey) {
        var compare = function (x, y) {
            if (x[sortkey] < y[sortkey])
                return -1;
            if (x[sortkey] > y[sortkey])
                return 1;
            return 0;
        }
        return compare;
    }

    if ([self nameservers])
    {
        var nameservers_array = [[self nameservers] componentsSeparatedByString:@","];
        if (nameservers_array)
        {
            nameservers_array = nameservers_array.map(
                function(item) { return item.trim(); }
            );
            nameservers_array.sort();
        }
    }

    [a_items enumerateObjectsUsingBlock:function(item) {
        a_array.push([item JSONFromObject]);
    }];
    a_array.sort(createCompare('host'));

    [aaaa_items enumerateObjectsUsingBlock:function(item) {
        aaaa_array.push([item JSONFromObject]);
    }];
    aaaa_array.sort(createCompare('host'));

    [cname_items enumerateObjectsUsingBlock:function(item) {
        cname_array.push([item JSONFromObject]);
    }];
    cname_array.sort(createCompare('alias'));

    [mx_items enumerateObjectsUsingBlock:function(item) {
        mx_array.push([item JSONFromObject]);
    }];
    mx_array.sort(createCompare('host'));

    [txt_items enumerateObjectsUsingBlock:function(item) {
        txt_array.push([item JSONFromObject]);
    }];
    txt_array.sort(createCompare('name'));

    [srv_items enumerateObjectsUsingBlock:function(item) {
        srv_array.push([item JSONFromObject]);
    }];
    srv_array.sort(createCompare('name'));

    [caa_items enumerateObjectsUsingBlock:function(item) {
        caa_array.push([item JSONFromObject]);
    }];
    caa_array.sort(createCompare('name'));

    // A space before or after a name or value is never meant. The edit field
    // does not show it, so it used to be saved back unseen.
    [a_array, aaaa_array, cname_array, mx_array, txt_array, srv_array, caa_array].forEach(
        function(records) {
            records.forEach(function(record) {
                for (var key in record)
                {
                    if (typeof record[key] == "string")
                        record[key] = record[key].trim();
                }
            });
        }
    );

    var json = {},
        couchKeys = ["_id", "_rev", "_attachments", "version", "active_rev", "prev_active_rev", "state","domain", "nameservers", "hostmaster", "refresh",
                     "retry", "expire", "ttl", "client_id", "template_id", "a", "aaaa", "cname", "mx", "txt", "srv", "caa"],
        cappuccinoValues = [coId, coRev, coAttachments, version, activeRev, prevActiveRev, state, domain, nameservers_array, hostmaster, refresh,
                            retry, expire, ttl, clientId, templateId, a_array, aaaa_array, cname_array, mx_array, txt_array, srv_array, caa_array];

    for (var i = 0; i < couchKeys.length; i++)
    {
        if (cappuccinoValues[i])
        {
            json[couchKeys[i]] = cappuccinoValues[i];
        }
    }
    // Always written, also when off: the worker reads a missing field as
    // "leave the zone as it is", and only an explicit false stops signing.
    json['is_dnssec'] = isDnssec ? true : false;
    if (dnssecDs && [[dnssecDs items] count] > 0)
    {
        json['dnssec_ds'] = [dnssecDs items];
    }
    if (dnssecDnskey)
    {
        json['dnssec_dnskey'] = dnssecDnskey;
    }
    json['type'] = [[self class] underscoreName];
    return json;
}

// What the registrar asks for: key tag, algorithm, digest type and digest of
// the SHA-256 DS (digest type 2); nil as long as there is no key.
- (CPArray)registrarDs
{
    var records = dnssecDs ? [dnssecDs items] : [];
    for (var i = 0; i < records.length; i++)
    {
        var parts = records[i].split(" ");
        if (parts[2] == "2")
            return parts;
    }
    return nil;
}

// What the worker or PowerDNS would refuse in this document, one line each;
// empty when it is fine. The same rules as document_problems() in
// desk/plugin/dns/dnsbase.py, which dns-check runs -- keep the two in step.
// Like there, the template's records count where the document has none of a
// type, and a `$ip_` variable counts as the address it stands for. An ipMap of
// nil (it could not be loaded) leaves the variables unchecked.
- (CPArray)problemsWithTemplate:(JSObject)template ipMap:(JSObject)ipMap
{
    var json = [self attributes],
        zone = json.domain,
        records = [],
        problems = [];

    if (!zone)
        return problems;

    // Function expressions closed with a semicolon: the Objective-J compiler
    // turns a declaration into an assignment, and without the semicolon the
    // next line starting with "(" would be read as a call of it.
    // A value that was never edited can be a number or missing.
    var text = function(value) {
        return value == null ? "" : String(value);
    };
    var inZone = function(name) {
        name = text(name);
        if (name.slice(-1) == ".")
            return name.slice(0, -1);
        if (name == "@")
            return zone;
        return name + "." + zone;
    };
    var srvName = function(name) {
        name = text(name).replace(/\.+$/, "");
        if (name == zone || name.slice(-zone.length - 1) == "." + zone)
            return name;
        return name + "." + zone;
    };
    // the text of a TXT value that is written as quoted strings
    var plainTxt = function(value) {
        value = text(value);
        if (!/^\s*"(?:[^"\\]|\\.)*"(?:\s+"(?:[^"\\]|\\.)*")*\s*$/.test(value))
            return value;
        return value.match(/"(?:[^"\\]|\\.)*"/g).map(function(part) {
            return part.slice(1, -1).replace(/\\(.)/g, "$1");
        }).join("");
    };
    // the address in its usual spelling, nil when it is none
    var address = function(type, value) {
        if (type == "A")
        {
            var isIp = /^(\d{1,3}\.){3}\d{1,3}$/.test(value) && value.split(".").every(function(part) {
                return String(Number(part)) == part && Number(part) <= 255;
            });
            return isIp ? value : nil;
        }
        try {
            return new URL("http://[" + value + "]/").hostname.slice(1, -1);
        } catch (error) {
            return nil;
        }
    };
    var isNumber = function(value, maximum) {
        return /^\d+$/.test(text(value)) && Number(value) <= maximum;
    };
    var entries = function(type) {
        var own = json[type] || [];
        return own.length > 0 ? own : (template && template[type]) || [];
    };
    // type, absolute name, value, the numbers in front of the value
    entries("a").forEach(function(r) { records.push(["A", inZone(r.host), r.ip, {}]); });
    entries("aaaa").forEach(function(r) { records.push(["AAAA", inZone(r.host), r.ipv6, {}]); });
    entries("cname").forEach(function(r) { records.push(["CNAME", inZone(r.alias), r.host, {}]); });
    entries("mx").forEach(function(r) { records.push(["MX", zone, r.host, {"priority": r.priority}]); });
    entries("txt").forEach(function(r) { records.push(["TXT", inZone(r.name), plainTxt(r.content), {}]); });
    entries("srv").forEach(function(r) {
        records.push(["SRV", srvName(r.name), r.targethost, {"priority": r.priority, "weight": r.weight, "port": r.port}]);
    });
    entries("caa").forEach(function(r) {
        records.push(["CAA", inZone(r.name), r.tag + " \"" + r.value + "\"", {"flag": r.flag}]);
    });

    var seen = {},
        typesAt = {};
    records.forEach(function(record) {
        var type = record[0],
            name = record[1],
            value = text(record[2]),
            numbers = record[3],
            label = type + " " + name;
        if (name.indexOf(" ") >= 0 || (type != "TXT" && type != "CAA" && value.indexOf(" ") >= 0))
            problems.push(label + ": a space in the name or value");
        if (name != zone && name.slice(-zone.length - 1) != "." + zone)
            problems.push(label + ": name is outside the zone");
        if (type == "A" || type == "AAAA")
        {
            var isVariable = value.indexOf("$ip_") == 0,
                resolved = isVariable && ipMap ? text(ipMap[value]) : value;
            if (isVariable && ipMap && !resolved)
                problems.push(label + ": unknown variable " + value);
            else if (!isVariable || ipMap)
            {
                var ip = address(type, resolved);
                if (ip)
                    value = ip;
                else
                    problems.push(label + ": '" + resolved + "' is not an " + (type == "A" ? "IPv4" : "IPv6") + " address");
            }
        }
        else if (type == "MX" || type == "SRV" || type == "CNAME")
            value = value.replace(/\.+$/, "");
        var content = [];
        for (var key in numbers)
        {
            if (!isNumber(numbers[key], key == "flag" ? 255 : 65535))
                problems.push(label + ": " + key + " '" + text(numbers[key]) + "' is not a valid number");
            content.push(text(numbers[key]));
        }
        content = content.concat(value).join(" ");
        var seenKey = [type, name, content].join("|");
        if (seen[seenKey])
            problems.push(label + ": '" + content + "' is there twice");
        seen[seenKey] = true;
        (typesAt[name] = typesAt[name] || []).push(type);
    });
    for (var name in typesAt)
    {
        var types = typesAt[name];
        if (types.indexOf("CNAME") < 0)
            continue;
        if (name == zone)
            problems.push("CNAME " + name + ": not allowed at the zone itself");
        else if (types.length > 1)
            problems.push("CNAME " + name + ": the name also has other records");
    }
    return problems;
}

+ (id)couchId
{
    var cType = [[self class] underscoreName];
    return [CPString stringWithFormat:@"%@-%@", cType, [self nextUUID]];
}

+ (CPURL)resourcePath
{
    return [CPURL URLWithString:@"/api/" + [self underscoreName] + @"s"];
}

- (id)init
{
    self = [super init];
    if (self)
    {
        a = [[COItemsParent alloc] initWithLabel: @"A"];
        aaaa = [[COItemsParent alloc] initWithLabel: @"AAAA"];
        cname = [[COItemsParent alloc] initWithLabel: @"CNAME"];
        mx = [[COItemsParent alloc] initWithLabel: @"MX"];
        txt = [[COItemsParent alloc] initWithLabel: @"TXT"];
        srv = [[COItemsParent alloc] initWithLabel: @"SRV"];
        caa = [[COItemsParent alloc] initWithLabel: @"CAA"];
        [self setVersion:1];
    }
    return self;
}

- (id)initFromCouch
{
    self = [self init];
    return self;
}

+ (id)resourceDidLoad:(CPString)aResponse
{
    var resource = [super resourceDidLoad: aResponse];
    if (resource)
    {
        [self addCouchVersion];
    }
    return resource;
}

@end
